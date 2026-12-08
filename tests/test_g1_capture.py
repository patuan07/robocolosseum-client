"""G1 capture station: store, upload pipeline, takes, media routes, GEM-X queue (fake command), PICO session (fake worker)."""
import hashlib
import json
import os
import stat
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from colosseum_client.g1_capture import media, server
from colosseum_client.g1_capture.clips import ClipRunner
from colosseum_client.g1_capture.media import GemxQueue, check_upload, probe
from colosseum_client.g1_capture.pico import PicoSession, Voice
from colosseum_client.g1_capture.server import create_app
from colosseum_client.g1_capture.store import Store

pytestmark = pytest.mark.skipif(not (media.shutil.which('ffmpeg') and media.shutil.which('ffprobe')), reason='needs ffmpeg')

FAKE_WORKER = textwrap.dedent('''
    import argparse, json, os, struct, sys, threading, time
    ap = argparse.ArgumentParser()
    ap.add_argument('--out'); ap.add_argument('--source')
    a = ap.parse_args()
    def emit(o): print(json.dumps(o), flush=True)
    with open(os.path.join(a.out, 'source.bin'), 'wb') as f:
        for i in range(100):
            row = [0.0] * 214
            row[0] = 1000.0 + i / 30
            f.write(struct.pack('<214d', *row))
    emit({'type': 'hello', 'human_parents': [-1, 0], 'g1_parents': [-1, 0, 1], 'g1_names': ['a', 'b', 'c'], 'source': a.source})
    quit_ = threading.Event()
    def reader():
        for line in sys.stdin:
            if line.strip() == 'quit':
                break
            if line.strip() == 'start':
                emit({'type': 'countdown', 't': 0.0, 'go_at': 3.0, 'seconds': 3.0})
                emit({'type': 'take_saved', 't': 1.5, 'take': {'take_id': 't001', 'in_s': 0.5, 'out_s': 1.5, 'status': 'keep', 'origin': 'page'},
                      'report': {'limit_s': {'left arm': 1.2}, 'gaps': [], 'preview_frames': 30}})
        quit_.set()
    threading.Thread(target=reader, daemon=True).start()
    n = 0
    while not quit_.is_set():
        n += 1
        emit({'type': 'frame', 't': n / 30, 'state': 'idle', 'human': [[0, 0, 1], [0, 0, 1.5]], 'g1': None})
        if n % 30 == 0:
            emit({'type': 'stats', 'hz': 90.0, 'rows': n, 'body': True, 'standing_h': 0.85, 'state': 'idle', 'calibrated': True})
        time.sleep(0.03)
    emit({'type': 'bye', 'rows': n, 'takes': []})
''')

FAKE_PREVIEW = textwrap.dedent('''
    import argparse, json
    ap = argparse.ArgumentParser()
    ap.add_argument('bin'); ap.add_argument('--from', dest='t0', type=float); ap.add_argument('--to', type=float); ap.add_argument('--out')
    a = ap.parse_args()
    n = int((a.to - a.t0) * 30) + 1
    json.dump({'fps': 30.0, 'from': a.t0, 'to': a.to, 'human_parents': [-1, 0], 'g1_parents': [-1, 0, 1], 'g1_names': ['a', 'b', 'c'],
               'human': [[[0, 0, 1], [0, 0, 1.5]]] * n, 'g1': [None] * n,
               'report': {'limit_s': {'left arm': 1.2}, 'gaps': [], 'missing_frames': 0}}, open(a.out, 'w'))
''')

FAKE_GEMX = ('sh -c "mkdir -p {out}/clip && cp {clip} {out}/clip/clip_1_incam.mp4 && cp {clip} {out}/clip/clip_1_global.mp4 '
             '&& echo x > {out}/clip/hpe_results.pt"')


def make_video(path: Path, size: str, rate: int = 30, seconds: int = 3) -> Path:
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', f'testsrc=size={size}:rate={rate}', '-t', str(seconds),
                    '-pix_fmt', 'yuv420p', str(path)], check=True)
    return path


@pytest.fixture(scope='session')
def video_hd(tmp_path_factory):
    return make_video(tmp_path_factory.mktemp('vid') / 'hd.mp4', '1280x720')


@pytest.fixture(scope='session')
def video_small(tmp_path_factory):
    return make_video(tmp_path_factory.mktemp('vid') / 'small.mp4', '320x240')


FAKE_CLIP = '''
import json, sys
from pathlib import Path
take = Path(sys.argv[1])
if (take / 'fail').exists():
    sys.exit('retargeter broke')
(take / 'clip.rawgs.npz').write_bytes(b'clip')
(take / 'g1points.json').write_text(json.dumps({'fps': 30.0, 'names': ['a', 'b', 'c'], 'points': [[[7, 7, 7]] * 3] * 5}))
print('chatter')
print(json.dumps({'frames': 10, 'start_tilt_deg': 75.0, 'problems': []}))
'''



@pytest.fixture
def station(tmp_path, monkeypatch):
    monkeypatch.setattr(media, 'gpu_free_mb', lambda: None)
    monkeypatch.setattr(server, 'gpu_free_mb', lambda: None)
    monkeypatch.setattr(server, 'gpu_processes', lambda: [])
    worker, preview = tmp_path / 'worker.py', tmp_path / 'preview.py'
    worker.write_text(FAKE_WORKER)
    preview.write_text(FAKE_PREVIEW)
    store = Store(tmp_path / 'data', campaign='test', versions={'client': {'commit': 'abc', 'dirty': False}})
    pico = PicoSession(store, python=Path(sys.executable), worker=worker, voice=Voice(enabled=False))
    gemx = GemxQueue(store, FAKE_GEMX, min_free_mb=0)
    make_clip = tmp_path / 'make_clip.py'
    make_clip.write_text(FAKE_CLIP)
    clips = ClipRunner(store, python=Path(sys.executable), script=make_clip)
    app = create_app(store, pico, gemx, Path(sys.executable), preview, operator='tester', clips=clips)
    with TestClient(app, base_url='http://127.0.0.1:8780') as client:
        client.store, client.gemx = store, gemx
        yield client


def wait_for(fn, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.1)
    raise AssertionError('timed out')


def upload(client, video: Path, kind='upload', ext='mp4') -> str:
    cid = client.post('/api/captures', json={'kind': kind}).json()['capture_id']
    r = client.put(f'/api/captures/{cid}/source?ext={ext}', content=video.read_bytes())
    assert r.status_code == 200, r.text
    return cid


def settled(client, cid):
    meta = client.get(f'/api/captures/{cid}').json()['meta']
    return meta if meta['state'] not in ('recording', 'normalizing') else None


def finished_take(client, cid):
    for t in client.get(f'/api/captures/{cid}').json()['takes']:
        if (t['processing'] or {}).get('state') in ('done', 'failed'):
            return t
    return None


def ready_capture(client, video) -> str:
    cid = upload(client, video)
    assert wait_for(lambda: settled(client, cid))['state'] == 'ready'
    return cid


# ---------------------------------------------------------------- store
def test_store_ids_and_take_numbering(tmp_path):
    s = Store(tmp_path, campaign='c')
    cid = s.create('upload')['capture_id']
    assert s.path(cid).is_dir() and s.meta(cid)['campaign'] == 'c'
    for bad in ('../x', 'nope', cid + 'x'):
        with pytest.raises(KeyError):
            s.path(bad)
    with pytest.raises(ValueError):
        s.create('bogus')
    a = s.add_take(cid, 1, 2, 'manual')
    b = s.add_take(cid, 0, 0.5, 'manual')
    assert (a['take_id'], b['take_id']) == ('t001', 't002')
    assert [t['take_id'] for t in s.takes(cid)] == ['t002', 't001']      # sorted by in point
    assert a['in_frame'] == 30 and a['out_frame'] == 60
    with pytest.raises(ValueError):
        s.add_take(cid, 2, 1, 'manual')


def test_store_edit_marks_processing_stale_and_rejects_bad_values(tmp_path):
    s = Store(tmp_path)
    cid = s.create('upload')['capture_id']
    t = s.add_take(cid, 1, 2, 'manual')['take_id']
    s.update_take(cid, t, processing={'state': 'done'})
    assert s.update_take(cid, t, verdict='keep')['processing'].get('stale') is None
    assert s.update_take(cid, t, out_s=2.5)['processing']['stale'] is True
    for bad in ({'verdict': 'great'}, {'category': 'bogus'}, {'in_s': 3}, {'created': 1}):
        with pytest.raises(ValueError):
            s.update_take(cid, t, **bad)
    with pytest.raises(KeyError):
        s.update_take(cid, 't999', verdict='keep')
    s.delete_take(cid, t)
    with pytest.raises(KeyError):
        s.delete_take(cid, t)


def test_store_source_is_hashed_read_only_and_tamper_evident(tmp_path):
    s = Store(tmp_path)
    cid = s.create('upload')['capture_id']
    f = s.path(cid) / 'source.mp4'
    f.write_bytes(b'abc')
    meta = s.finalize_source(cid, 'source.mp4')
    assert meta['source']['sha256'] == hashlib.sha256(b'abc').hexdigest() and meta['source']['bytes'] == 3
    assert not f.stat().st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)
    assert s.verify_source(cid)
    f.chmod(0o644)
    f.write_bytes(b'abd')
    assert not s.verify_source(cid)


def test_collect_versions_shape():
    v = server.collect_versions()
    assert set(v) == {'client', 'sonic-workspace', 'gem-x', 'pico_retarget_sha256'}
    assert set(v['client']) == {'commit', 'dirty'}


# ---------------------------------------------------------------- pages, state, preflight
def test_index_static_and_state(station):
    assert 'G1 capture station' in station.get('/').text
    assert station.get('/static/app.js').status_code == 200
    assert station.get('/static/view3d.js').status_code == 200
    st = station.get('/api/state').json()
    assert st['campaign'] == 'test' and st['operator'] == 'tester' and st['pico']['running'] is False
    assert {'queue', 'current'} <= set(st['gemx']) and 'free_mb' in st['gpu']


def test_preflight_kinds(station):
    video = {c['id']: c for c in station.get('/api/preflight?kind=video').json()}
    assert {'disk', 'ffmpeg', 'ffprobe', 'gemx', 'gpu', 'tripod', 'framing'} <= set(video)
    assert video['gpu']['info'] and video['tripod']['manual'] and video['ffmpeg']['ok']
    pico = {c['id'] for c in station.get('/api/preflight?kind=pico').json()}
    assert {'disk', 'worker', 'standing', 'battery', 'calibration'} <= pico
    assert station.get('/api/preflight?kind=other').status_code == 400


# ---------------------------------------------------------------- video upload
def test_upload_is_normalized_to_30fps_and_source_kept(station, video_hd):
    cid = ready_capture(station, video_hd)
    meta = station.get(f'/api/captures/{cid}').json()['meta']
    work = station.store.path(cid) / 'work.mp4'
    info = probe(work)
    assert info['fps'] == 30 and info['width'] == 1280 and meta['work']['file'] == 'work.mp4'
    assert abs(meta['work']['duration'] - 3) < 0.2
    src = station.store.path(cid) / 'source.mp4'
    assert src.read_bytes() == video_hd.read_bytes()
    assert meta['source']['sha256'] and not src.stat().st_mode & stat.S_IWUSR
    assert station.store.verify_source(cid)


def test_upload_rejects_low_resolution(station, video_small):
    cid = upload(station, video_small)
    meta = wait_for(lambda: settled(station, cid))
    assert meta['state'] == 'rejected' and 'resolution' in ' '.join(meta['reasons'])
    assert not (station.store.path(cid) / 'work.mp4').exists()
    assert check_upload({'width': 1280, 'height': 720, 'fps': 15, 'duration': 3})


def test_upload_errors(station, video_hd):
    cid = station.post('/api/captures', json={'kind': 'upload'}).json()['capture_id']
    assert station.put(f'/api/captures/{cid}/source?ext=exe', content=b'x').status_code == 400
    assert station.put(f'/api/captures/{cid}/source?ext=mp4', content=b'').status_code == 400
    assert station.put(f'/api/captures/{cid}/source?ext=mp4', content=b'not a video' * 100).status_code == 200
    assert wait_for(lambda: settled(station, cid))['state'] == 'failed'
    assert station.put(f'/api/captures/{cid}/source?ext=mp4', content=b'x').status_code == 409
    assert station.post('/api/captures', json={'kind': 'pico'}).status_code == 400
    assert station.get('/api/captures/20000101-000000-upload-0000').status_code == 404


# ---------------------------------------------------------------- takes
def test_take_crud_and_validation(station, video_hd):
    cid = ready_capture(station, video_hd)
    base = f'/api/captures/{cid}/takes'
    t = station.post(base, json={'in_s': 0.5, 'out_s': 2.0, 'label': 'wave', 'category': 'upper-body', 'difficulty': 7}).json()
    assert t['origin'] == 'manual' and t['label'] == 'wave' and t['in_frame'] == 15 and t['verdict'] == 'pending'
    tid = t['take_id']
    assert (t['difficulty'], t['difficulty_scale']) == (7, 10)
    assert station.patch(f'{base}/{tid}', json={'verdict': 'keep', 'out_s': 2.5}).json()['verdict'] == 'keep'
    for bad in ({'verdict': 'great'}, {'category': 'bogus'}, {'difficulty': 11}, {'difficulty': 0}, {'difficulty': True}, {'difficulty_scale': 10}, {'flight': True}, {'in_s': 3.0}, {'out_s': 99},
                {'processing': {'state': 'done'}}, {'label': 3}):
        assert station.patch(f'{base}/{tid}', json=bad).status_code == 400, bad
    assert station.post(base, json={'in_s': 2, 'out_s': 1}).status_code == 400
    assert station.post(base, json={'in_s': 1}).status_code == 400
    assert station.patch(f'{base}/t099', json={'verdict': 'keep'}).status_code == 404
    assert station.delete(f'{base}/{tid}').status_code == 200
    assert station.get(f'/api/captures/{cid}').json()['takes'] == []
    assert station.delete(f'{base}/{tid}').status_code == 404


def test_live_markers_before_and_after_normalization(station, video_hd):
    cid = station.post('/api/captures', json={'kind': 'webcam'}).json()['capture_id']
    made = station.post(f'/api/captures/{cid}/live_markers',
                        json=[{'in_s': 0.5, 'out_s': 1.5}, {'in_s': 2.5, 'out_s': 9.0}, {'in_s': 5.0, 'out_s': 6.0}]).json()
    assert [m['origin'] for m in made] == ['live-marker'] * 3
    assert station.post(f'/api/captures/{cid}/live_markers', json=[{'in_s': 2, 'out_s': 1}]).status_code == 400
    assert station.put(f'/api/captures/{cid}/source?ext=mp4', content=video_hd.read_bytes()).status_code == 200
    meta = wait_for(lambda: settled(station, cid))
    assert meta['state'] == 'ready'
    takes = station.get(f'/api/captures/{cid}').json()['takes']
    assert [(t['in_s'], t['origin']) for t in takes] == [(0.5, 'live-marker'), (2.5, 'live-marker')]
    assert takes[1]['out_s'] <= meta['work']['duration']      # clamped; the marker past the end was dropped
    late = station.post(f'/api/captures/{cid}/live_markers', json=[{'in_s': 1, 'out_s': 50}]).json()
    assert late[0]['out_s'] <= meta['work']['duration']


# ---------------------------------------------------------------- media routes
def test_media_range_and_traversal(station, video_hd):
    cid = ready_capture(station, video_hd)
    other = ready_capture(station, video_hd)
    r = station.get(f'/media/{cid}/work.mp4', headers={'Range': 'bytes=0-99'})
    assert r.status_code == 206 and len(r.content) == 100 and r.headers['content-range'].startswith('bytes 0-99/')
    for path in (f'/media/{cid}/%2e%2e/{other}/work.mp4', f'/media/{cid}/..%2f{other}%2fwork.mp4',
                 f'/media/{cid}/source.mp4', f'/media/{cid}/capture.json', f'/media/{cid}/takes/%2e%2e/source.mp4',
                 f'/media/{cid}/%2fetc%2fpasswd', '/media/..%2f..%2fetc/passwd', '/media/nope/work.mp4'):
        assert station.get(path).status_code == 404, path
    (station.store.path(cid) / 'takes').mkdir(exist_ok=True)
    (station.store.path(cid) / 'takes' / 'link').symlink_to(station.store.path(other) / 'source.mp4')
    assert station.get(f'/media/{cid}/takes/link').status_code == 404


# ---------------------------------------------------------------- GEM-X queue (fake command) and approval
def test_gemx_process_then_approve(station, video_hd):
    cid = ready_capture(station, video_hd)
    base = f'/api/captures/{cid}'
    tid = station.post(f'{base}/takes', json={'in_s': 1.0, 'out_s': 2.0}).json()['take_id']
    assert station.post(f'{base}/approve').status_code == 409                 # nothing marked keep
    station.patch(f'{base}/takes/{tid}', json={'verdict': 'keep'})
    r = station.post(f'{base}/approve')
    assert r.status_code == 409 and tid in r.json()['detail']                 # kept but not processed
    assert station.post(f'{base}/takes/{tid}/process').json()['processing']['state'] in ('queued', 'running')
    take = wait_for(lambda: finished_take(station, cid))
    assert take['processing']['state'] == 'done', take['processing']
    p = take['processing']
    assert p['clip_start_s'] == 0.0 and sorted(p['overlays']) == ['gemx/clip/clip_1_global.mp4', 'gemx/clip/clip_1_incam.mp4']
    assert station.get(f"/media/{cid}/takes/{tid}/{p['overlays'][0]}", headers={'Range': 'bytes=0-9'}).status_code == 206
    station.patch(f'{base}/takes/{tid}', json={'out_s': 2.2})                 # editing makes it stale again
    assert station.post(f'{base}/approve').status_code == 409
    station.post(f'{base}/takes/{tid}/process')
    wait_for(lambda: station.get(base).json()['takes'][0]['processing']['state'] == 'done'
             and not station.get(base).json()['takes'][0]['processing'].get('stale'))
    meta = station.post(f'{base}/approve', json={'operator': 'lead'}).json()
    assert meta['approved_by'] == 'lead' and meta['approved_takes'] == [tid]
    doc = json.loads((station.store.path(cid) / 'approved.json').read_text())
    assert doc['take_ids'] == [tid] and doc['campaign'] == 'test' and 'versions' in doc
    assert station.store.verify_source(cid)                                   # nothing touched the source
    assert station.get('/api/captures').json()[0]['n_keep'] >= 1
    clip = wait_for(lambda: [c for c in station.get('/api/captures').json()[0]['clips'] if c['state'] == 'done'])[0]
    assert clip['take_id'] == tid and 'tilted' in clip['warnings'][0]         # approving built the G1 clip
    assert station.post(f'{base}/clips').json()[0]['state'] == 'done'


# ---------------------------------------------------------------- PICO session against a fake worker
def test_take_over_20s_is_kept_but_not_processed(station, video_hd):
    cid = ready_capture(station, video_hd)
    base = f'/api/captures/{cid}'
    tid = station.store.add_take(cid, 0.0, 20.5, origin='live-marker')['take_id']
    r = station.post(f'{base}/takes/{tid}/process')
    assert r.status_code >= 400 and 'limit is 20 s' in r.text
    assert station.store.takes(cid)[0]['processing'] is None

    station.patch(f'{base}/takes/{tid}', json={'out_s': 2.0})
    assert station.post(f'{base}/takes/{tid}/process').status_code == 200


def test_pico_session_end_to_end(station, tmp_path):
    assert station.post('/api/pico/start', json={'source': '/no/such.bin'}).status_code == 400
    assert station.post('/api/pico/cmd', json={'cmd': 'start'}).status_code == 409
    meta = station.post('/api/pico/start', json={'source': 'live', 'operator': 'tester'}).json()
    cid = meta['capture_id']
    assert station.post('/api/pico/start', json={'source': 'live'}).status_code == 409
    assert station.get('/api/state').json()['pico']['running'] is True
    with station.websocket_connect('ws://127.0.0.1:8780/ws/pico') as ws:
        seen = {}
        while not {'hello', 'frame', 'stats'} <= set(seen):
            m = ws.receive_json()
            seen[m['type']] = m
        assert seen['hello']['g1_parents'] == [-1, 0, 1] and seen['frame']['human'][1] == [0, 0, 1.5]
        assert station.post('/api/pico/cmd', json={'cmd': 'bogus'}).status_code == 400
        station.post('/api/pico/cmd', json={'cmd': 'start'})
        while (m := ws.receive_json())['type'] != 'take_saved':
            pass
        assert m['take_id'] == 't001'
    checks = {c['id']: c['ok'] for c in station.get('/api/preflight?kind=pico').json()}
    assert checks['worker'] and 'test_take' not in checks
    done = station.post('/api/pico/stop').json()
    assert done['state'] == 'ready' and abs(done['duration'] - 3.3) < 0.01 and done['source']['sha256']
    assert station.post('/api/pico/stop').status_code == 409
    takes = station.get(f'/api/captures/{cid}').json()['takes']
    assert [(t['take_id'], t['origin'], t['report']['limit_s']) for t in takes] == [('t001', 'page', {'left arm': 1.2})]
    assert station.get(f'/api/captures/{cid}/takes/t001/preview').status_code == 404
    assert station.post(f'/api/captures/{cid}/takes/t001/process').status_code == 200
    take = wait_for(lambda: finished_take(station, cid))
    assert take['processing']['state'] == 'done', take['processing']
    prev = station.get(f'/api/captures/{cid}/takes/t001/preview').json()
    assert prev['from'] == 0.5 and len(prev['human']) == 31 and take['processing']['report']['limit_s'] == {'left arm': 1.2}
    assert station.store.verify_source(cid)


def test_delete_moves_the_recording_to_trash(station, video_hd):
    cid = upload(station, video_hd)
    wait_for(lambda: station.store.meta(cid)['state'] == 'ready')
    tid = station.post(f'/api/captures/{cid}/takes', json={'in_s': 0.5, 'out_s': 1.5}).json()['take_id']
    station.store.update_take(cid, tid, processing={'state': 'running'})
    r = wait_for(lambda: station.delete(f'/api/captures/{cid}'))
    assert r.status_code == 409 and 'processed' in r.json()['detail']
    station.store.update_take(cid, tid, processing=None)
    assert station.delete(f'/api/captures/{cid}').status_code == 200
    assert station.get('/api/captures').json() == [] and station.get(f'/api/captures/{cid}').status_code == 404
    assert (station.store.root / '.trash' / cid / 'source.mp4').exists()
    assert station.delete(f'/api/captures/{cid}').status_code == 404


def test_the_running_pico_session_cannot_be_deleted(station):
    cid = station.post('/api/pico/start', json={'source': 'live'}).json()['capture_id']
    assert station.delete(f'/api/captures/{cid}').status_code == 409
    station.post('/api/pico/stop')
    assert station.delete(f'/api/captures/{cid}').status_code == 200


def test_pico_data_state(tmp_path):
    pico = PicoSession(Store(tmp_path), voice=Voice(enabled=False))
    pico.proc = type('Alive', (), {'poll': lambda self: None})()
    assert pico.data_state() == 'none'
    pico.stats, pico.stats_at = {'hz': 88.0, 'body': True}, time.time()
    assert pico.data_state() == 'ok'
    pico.stats = {'hz': 88.0, 'body': False}
    assert pico.data_state() == 'no_body'
    pico.stats = {'hz': 0.0, 'body': True}
    assert pico.data_state() == 'none'
    pico.stats, pico.stats_at = {'hz': 88.0, 'body': True}, time.time() - 10
    assert pico.data_state() == 'none'


def test_pico_unavailable_reports_problem(tmp_path):
    store = Store(tmp_path)
    pico = PicoSession(store, python=tmp_path / 'nope', worker=tmp_path / 'nope.py', voice=Voice(enabled=False))
    with pytest.raises(RuntimeError, match='teleop python not found'):
        pico.start()
    assert not os.listdir(tmp_path)


def test_overlay_reencoded_for_browser(tmp_path):
    """GEM-X writes some overlays as MPEG-4 Part 2 (mp4v), which browsers refuse to play."""
    p = tmp_path / 'clip_1_incam.mp4'
    subprocess.run(['ffmpeg', '-y', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc=size=320x240:rate=30:duration=1',
                    '-c:v', 'mpeg4', str(p)], check=True)
    media.browser_playable(p)
    codec = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries', 'stream=codec_name',
                            '-of', 'csv=p=0', str(p)], capture_output=True, text=True).stdout.strip()
    assert codec == 'h264'
    assert not list(tmp_path.glob('*.part.mp4'))


FAKE_JOINTS = textwrap.dedent('''
    import argparse, os
    ap = argparse.ArgumentParser(); ap.add_argument('pt'); ap.add_argument('--out')
    a = ap.parse_args()
    assert os.environ['CUDA_VISIBLE_DEVICES'] == ''          # the preview never takes the shared GPU
    open(a.out, 'w').write('joints')
''')
FAKE_VIDEO_PREVIEW = textwrap.dedent('''
    import argparse, json, sys
    ap = argparse.ArgumentParser()
    ap.add_argument('joints'); ap.add_argument('--clip-start', type=float); ap.add_argument('--from', dest='t0', type=float)
    ap.add_argument('--to', type=float); ap.add_argument('--out')
    a = ap.parse_args()
    if a.t0 > 1.5: sys.exit('no body in this range')
    n = int((a.to - a.t0) * 30) + 1
    json.dump({'fps': 30.0, 'from': a.t0, 'to': a.to, 'clip_start': a.clip_start, 'human_parents': [-1, 0], 'g1_parents': [-1],
               'g1_names': ['pelvis'], 'human': [[[0, 0, 1], [0, 0, 1.5]]] * n, 'g1': [[[0, 0, 0.8]]] * n,
               'report': {'limit_s': {'waist': 0.7}, 'gaps': [], 'missing_frames': 0, 'source': 'video'}}, open(a.out, 'w'))
''')


def test_video_take_gets_g1_preview_and_failure_keeps_overlays(station, video_hd, tmp_path):
    from colosseum_client.g1_capture.media import VideoPreview
    (tmp_path / 'gemx_joints.py').write_text(FAKE_JOINTS)
    (tmp_path / 'video_preview.py').write_text(FAKE_VIDEO_PREVIEW)
    py = Path(sys.executable)
    station.gemx.video_preview = VideoPreview(py, tmp_path / 'gemx_joints.py', py, tmp_path / 'video_preview.py')
    cid = ready_capture(station, video_hd)
    base = f'/api/captures/{cid}'
    good = station.post(f'{base}/takes', json={'in_s': 1.0, 'out_s': 2.0}).json()['take_id']
    bad = station.post(f'{base}/takes', json={'in_s': 2.0, 'out_s': 2.9}).json()['take_id']
    for tid in (good, bad):
        station.post(f'{base}/takes/{tid}/process')
    takes = wait_for(lambda: (lambda ts: ts if all((t['processing'] or {}).get('state') == 'done' for t in ts) else None)(
        station.get(base).json()['takes']))
    p = {t['take_id']: t['processing'] for t in takes}
    assert p[good]['preview'] == f'takes/{good}/preview.json' and p[good]['report']['limit_s'] == {'waist': 0.7}
    j = station.get(f'{base}/takes/{good}/preview').json()
    assert j['from'] == 1.0 and j['clip_start'] == 0.0 and len(j['human']) == 31
    assert p[bad]['preview'] is None and 'no body in this range' in p[bad]['preview_error']
    assert p[bad]['overlays']                                                  # the overlays still came through


def test_g1_clip_job_status_staleness_and_retry(tmp_path):
    script = tmp_path / 'make_clip.py'
    script.write_text(FAKE_CLIP)
    store = Store(tmp_path / 'data', campaign='test', versions={})
    cid = store.create('pico')['capture_id']
    tid = store.add_take(cid, 1.0, 2.0, 'manual')['take_id']
    runner = ClipRunner(store, python=Path(sys.executable), script=script)
    assert runner.status(cid, tid) == {'state': 'none'}
    assert not (store.path(cid) / 'takes' / tid).exists()                       # asking creates nothing

    def settled_clip():
        s = runner.status(cid, tid)
        return s if s['state'] in ('done', 'failed') else None

    (store.take_dir(cid, tid) / 'fail').write_text('')
    runner.submit(cid, tid)
    failed = wait_for(settled_clip)
    assert failed['state'] == 'failed' and 'retargeter broke' in failed['error']
    (store.take_dir(cid, tid) / 'fail').unlink()
    runner.submit(cid, tid)                                                     # a failed build can be retried
    done = wait_for(settled_clip)
    assert done['state'] == 'done' and 'tilted 75 degrees' in done['warnings'][0]
    assert runner.submit(cid, tid)['finished'] == done['finished']              # not built twice
    store.update_take(cid, tid, out_s=2.5)
    assert runner.status(cid, tid) == {'state': 'none'}                         # edited take: out of date
    with pytest.raises(KeyError):
        runner.status(cid, 't999')


# ---------------------------------------------------------------- fixes: clip preview, restarts, event times
def test_review_preview_shows_the_clip_the_policy_gets(station, tmp_path):
    rec = tmp_path / 'rec.bin'
    rec.write_bytes(b'x')
    cid = station.post('/api/pico/start', json={'source': str(rec)}).json()['capture_id']
    wait_for(lambda: (station.store.path(cid) / 'source.bin').exists())
    time.sleep(0.5)
    station.post('/api/pico/stop')
    base = f'/api/captures/{cid}'
    tid = station.post(f'{base}/takes', json={'in_s': 0.5, 'out_s': 1.5}).json()['take_id']
    station.post(f'{base}/takes/{tid}/process')
    take = wait_for(lambda: next((t for t in station.get(base).json()['takes']
                                  if (t.get('g1clip') or {}).get('state') == 'done'), None))      # no approval needed
    assert take['g1clip']['warnings'] and 'g1clip' not in station.store.takes(cid)[0]
    doc = station.get(f'{base}/takes/{tid}/preview').json()
    assert doc['g1_source'] == 'clip' and len(doc['g1']) == len(doc['human']) and doc['g1'][-1] == [[7, 7, 7]] * 3
    station.patch(f'{base}/takes/{tid}', json={'out_s': 1.4})                  # edited: that clip no longer applies
    assert station.get(f'{base}/takes/{tid}/preview').json()['g1_source'] == 'estimate'


def test_restart_frees_takes_left_queued_or_running(tmp_path):
    store = Store(tmp_path / 'data')
    cid = store.create('pico')['capture_id']
    for state in ('queued', 'running', 'waiting_gpu', 'done'):
        tid = store.add_take(cid, 0, 1, origin='manual')['take_id']
        store.update_take(cid, tid, processing={'state': state})
    preview = tmp_path / 'p.py'
    preview.write_text('')
    create_app(store, PicoSession(store, voice=Voice(enabled=False)), GemxQueue(store, 'true'), Path(sys.executable), preview)
    jobs = [t['processing'] for t in store.takes(cid)]
    assert [j['state'] for j in jobs] == ['failed', 'failed', 'failed', 'done']
    assert 'restarted' in jobs[0]['error']


def test_event_log_keeps_the_clock_time(tmp_path):
    store = Store(tmp_path / 'data')
    cid = store.create('pico')['capture_id']
    store.log(cid, 'pico_take_saved', t=1.5)
    e = json.loads((store.path(cid) / 'events.jsonl').read_text().splitlines()[-1])
    assert e['t_session'] == 1.5 and e['t'] > 1e9
