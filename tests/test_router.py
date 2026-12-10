"""The stand-in router and the station's link to it."""
import hashlib
import itertools
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from colosseum_client.g1_capture.router import create_router
from colosseum_client.g1_capture.router_client import FILES, SENT, ColosseumLink, RouterLink
from colosseum_client.g1_capture.rollout import Rollout

from test_rollout import TAKE, Fake, make, reaches, run_side, wait_for

KEYS = ['a', 'b', 'c']
GROUP = {'campaign': 'test', 'mode': 'sim', 'input': 'clip'}


def request(rid, **kw):
    return {'rollout_id': rid, **GROUP, 'take': {'capture_id': 'c1', 'take_id': 't1'}, 'controllers': KEYS, **kw}


@pytest.fixture
def api(tmp_path):
    return TestClient(create_router(tmp_path / 'router'))


def test_pairs_are_balanced_and_repeatable(api):
    pairs = [api.post('/g1/eval/next', json=request(f'r{i}')).json() for i in range(6)]
    seen = [tuple(sorted(p.values())) for p in pairs]
    for pair in itertools.combinations(KEYS, 2):
        assert seen.count(pair) == 2
    assert api.post('/g1/eval/next', json=request('r0')).json() == pairs[0]      # a lost reply asks again
    other = request('r0', take={'capture_id': 'c2', 'take_id': 't1'})
    assert api.post('/g1/eval/next', json=other).status_code == 409


def test_discarded_evaluations_do_not_count(api):
    first = sorted(api.post('/g1/eval/next', json=request('r0')).json().values())
    api.post('/g1/eval/r0/abort')
    assert api.get('/g1/status').json() == {'evaluations': {'aborted': 1}}
    again = {tuple(sorted(api.post('/g1/eval/next', json=request(f'r{i}')).json().values())) for i in range(1, 4)}
    assert tuple(first) in again and len(again) == 3


def test_held_evaluations_still_count_and_can_finish_or_be_discarded(api):
    first = tuple(sorted(api.post('/g1/eval/next', json=request('r0')).json().values()))
    assert api.post('/g1/eval/r0/hold').json() == {'ok': True}
    assert api.get('/g1/status').json() == {'evaluations': {'held': 1}}
    assert api.post('/g1/eval/r0/hold').json() == {'ok': True}                        # asking twice changes nothing
    assert api.post('/g1/eval/nope/hold').json() == {'ok': True}                      # unknown id: nothing to hold
    later = [tuple(sorted(api.post('/g1/eval/next', json=request(f'r{i}')).json().values())) for i in range(1, 3)]
    assert first not in later                                                         # the held pair is not offered again
    assert sorted(api.post('/g1/eval/next', json=request('r0')).json().values()) == list(first)
    api.post('/g1/eval/r0/abort')
    assert api.get('/g1/status').json()['evaluations']['aborted'] == 1


def test_browsers_and_bad_ids_are_refused(api):
    assert api.post('/g1/eval/next', json=request('r0'), headers={'Origin': 'http://evil.example'}).status_code == 403
    assert api.get('/g1/status', headers={'Host': 'evil.example'}).status_code == 403
    assert api.post('/g1/eval/next', json=request('../x')).status_code == 400


def finish(r):
    for x in 'AB':
        run_side(r, x)
    r.score({'sides': {x: {'success': True, 'fell': False, 'follow': 50} for x in 'AB'},
             'factors': {f: 'tie' for f in ('speed', 'smoothness', 'safety', 'precision')}, 'preference': 'tie'})
    return r.s['root']


def station(tmp_path, monkeypatch, link):
    r = make(tmp_path, monkeypatch)
    r.router = link
    link.start(r.store.root / 'rollouts', lambda: r.holding() or any(c.active for c in r.controllers))
    return r


def test_station_uses_the_router_and_sends_the_result(tmp_path, monkeypatch):
    api = TestClient(create_router(tmp_path / 'router'))
    r = station(tmp_path, monkeypatch, RouterLink('http://testserver', http=api, retry_s=0.05))
    try:
        r.new(TAKE['capture_id'], TAKE['take_id'], 'tester')
        record = tmp_path / 'router/evaluations' / f'{r.s["id"]}.json'
        assert json.loads(record.read_text())['controllers'] == [r.s['map'][x].key for x in 'AB']
        assert r.s['assigned_by'] == 'router'
        root = finish(r)
        wait_for(lambda: (root / SENT).exists())
        doc = json.loads(record.read_text())
        assert doc['state'] == 'done' and doc['result'] == json.loads((root / 'result.json').read_text())
    finally:
        r.shutdown()


def test_station_works_without_the_router_and_sends_later(tmp_path, monkeypatch):
    def down(request):
        raise httpx.ConnectError('down')
    dead = httpx.Client(base_url='http://testserver', transport=httpx.MockTransport(down))
    r = station(tmp_path, monkeypatch, RouterLink('http://testserver', http=dead, retry_s=0.05))
    try:
        r.new(TAKE['capture_id'], TAKE['take_id'], 'tester')
        assert r.s['assigned_by'] == 'station'
        root = finish(r)
        assert json.loads((root / 'result.json').read_text())['assigned_by'] == 'station'
        assert not (root / SENT).exists()
        api = TestClient(create_router(tmp_path / 'router'))      # the router comes back
        link = RouterLink('http://testserver', http=api)
        assert link.send_pending(r.store.root / 'rollouts') == 0 and (root / SENT).exists()
        assert api.get('/g1/status').json() == {'evaluations': {'done': 1}}
    finally:
        r.shutdown()


def test_discard_is_reported_and_a_station_without_router_is_unchanged(tmp_path, monkeypatch):
    api = TestClient(create_router(tmp_path / 'router'))
    r = station(tmp_path, monkeypatch, RouterLink('http://testserver', http=api))
    try:
        r.new(TAKE['capture_id'], TAKE['take_id'], 'tester')
        r.discard()
        wait_for(lambda: api.get('/g1/status').json() == {'evaluations': {'aborted': 1}})
    finally:
        r.shutdown()
    plain = make(tmp_path / 'plain', monkeypatch)
    try:
        plain.new(TAKE['capture_id'], TAKE['take_id'], 'tester')
        assert 'assigned_by' not in json.loads((finish(plain) / 'result.json').read_text())
    finally:
        plain.shutdown()


def test_a_late_assignment_reply_does_not_lose_the_result(tmp_path, monkeypatch):
    api = TestClient(create_router(tmp_path / 'router'))

    class Late(RouterLink):
        def assign(self, request):
            super().assign(request)                   # the router saves its pick, the reply never arrives
            return None

    r = station(tmp_path, monkeypatch, Late('http://testserver', http=api, retry_s=0.05))
    try:
        r.new(TAKE['capture_id'], TAKE['take_id'], 'tester')
        record = tmp_path / 'router/evaluations' / f'{r.s["id"]}.json'
        picked = json.loads(record.read_text())['controllers']
        # the station's own pick is random: force one that differs from the router's
        by_key = {c.key: c for c in r.controllers}
        r.s['map'] = {'A': by_key[picked[1]], 'B': by_key[picked[0]]}
        ran = picked[::-1]
        assert r.s['assigned_by'] == 'station'
        root = finish(r)
        wait_for(lambda: (root / SENT).exists())
        assert json.loads((root / SENT).read_text())['ok']
        doc = json.loads(record.read_text())
        assert (doc['state'], doc['assigned_by']) == ('done', 'station')
        assert doc['controllers'] == ran and doc['router_picked'] == picked
        wait_for(lambda: (root / FILES).exists())
    finally:
        r.shutdown()


def test_only_the_station_s_own_pick_may_differ_from_the_assignment(api):
    pair = api.post('/g1/eval/next', json=request('r0')).json()
    take = {'capture_id': 'c1', 'take_id': 't1'}

    def body(assigned_by, take=take):
        sides = {'A': {'controller': pair['B']}, 'B': {'controller': pair['A']}}
        return {**GROUP, 'result': {'rollout_id': 'r0', 'assigned_by': assigned_by, 'take': take, 'sides': sides}}

    assert api.post('/g1/eval/r0/result', json=body('router')).status_code == 409
    other = {'capture_id': 'c2', 'take_id': 't1'}
    assert api.post('/g1/eval/r0/result', json=body('station', other)).status_code == 409
    assert api.post('/g1/eval/r0/result', json=body('station')).status_code == 200


def evaluation(tmp_path):
    """A data folder as the station leaves it after a scored evaluation made with a router."""
    data = tmp_path / 'data'
    take = data / 'cap' / 'takes' / 't001'
    (take / 'gemx' / 'preprocess').mkdir(parents=True)
    folder = data / 'rollouts' / 'r1'
    folder.mkdir(parents=True)
    for path, content in ((data / 'cap/source.mp4', b'video'), (data / 'cap/capture.json', b'{}'),
                          (take / 'clip.rawgs.npz', b'clip' * 500000), (take / 'gemx.log', b'log'),
                          (take / 'gemx/preprocess/vit.pt', b'features'), (folder / 'a.mp4', b'same'),
                          (folder / 'b.mp4', b'same'), (folder / 'server.log', b'log')):
        path.write_bytes(content)
    result = {'rollout_id': 'r1', 'assigned_by': 'station', 'router_group': GROUP,
              'take': {'capture_id': 'cap', 'take_id': 't001'}, 'sides': {x: {'controller': x.lower()} for x in 'AB'}}
    (folder / 'result.json').write_text(json.dumps(result))
    return data / 'rollouts', folder


def test_files_are_uploaded_once_and_checked(tmp_path):
    rollouts, folder = evaluation(tmp_path)
    api = TestClient(create_router(tmp_path / 'router'))
    link = RouterLink('http://testserver', http=api)
    assert link.upload_pending(rollouts) == 0 and not (folder / FILES).exists()      # not before the result
    link.send_pending(rollouts)
    assert link.upload_pending(rollouts) == 0
    listed = json.loads((tmp_path / 'router/evaluations/r1.json').read_text())['files']
    assert [f['name'] for f in listed] == ['capture/capture.json', 'capture/source.mp4', 'rollout/a.mp4',
                                           'rollout/b.mp4', 'take/clip.rawgs.npz']
    blobs = sorted(p.name for p in (tmp_path / 'router/blobs').iterdir())
    assert blobs == sorted({f['sha256'] for f in listed}) and len(blobs) == 4         # a.mp4 and b.mp4 are one
    for f in listed:
        assert hashlib.sha256((tmp_path / 'router/blobs' / f['sha256']).read_bytes()).hexdigest() == f['sha256']
    assert json.loads((folder / FILES).read_text())['ok']


def test_upload_pauses_while_a_controller_is_busy(tmp_path):
    rollouts, folder = evaluation(tmp_path)
    api = TestClient(create_router(tmp_path / 'router'))
    link = RouterLink('http://testserver', http=api)
    link.send_pending(rollouts)
    calls = itertools.count()
    link.busy = lambda: next(calls) > 3                   # a run begins in the middle of the upload
    assert link.upload_pending(rollouts) == 1 and not (folder / FILES).exists()
    assert not list((tmp_path / 'router/blobs').glob('*.part'))
    link.busy = lambda: False
    assert link.upload_pending(rollouts) == 0 and (folder / FILES).exists()


def test_a_wrong_or_unknown_file_is_not_kept(api, tmp_path):
    sha = hashlib.sha256(b'right').hexdigest()
    assert api.put(f'/g1/files/{sha}', content=b'wrong').status_code == 400
    assert api.head(f'/g1/files/{sha}').status_code == 404 and not list((tmp_path / 'router/blobs').iterdir())
    assert api.put('/g1/files/..%2Fx', content=b'x').status_code in (400, 404)
    assert api.post('/g1/eval/r1/files', json={'files': [{'name': 'n', 'size': 5, 'sha256': sha}]}).status_code == 425


# ---------------------------------------------------------------- the routes of the real client API

TOKEN, INST = 'tok-test', 'National University of Singapore'
AUTH = {'Authorization': f'Bearer {TOKEN}', 'X-Colosseum-Institution': 'National%20University%20of%20Singapore'}


def next_body(rid='r0', **kw):
    return {'robot_id': 'g1', 'track': 'open', 'instruction': 'wave the right hand', 'scene': 'lab', 'evaluator': 'E. Valuator',
            'institution': INST, 'country': 'SG', 'test': True, 'cameras': ['rollout_view'],
            'x_g1': {'rollout_id': rid, **GROUP, 'take': {'capture_id': 'c1', 'take_id': 't1'}, 'controllers': KEYS}, **kw}


RESULT = {'outcomes': {'A': {'success': True, 'partial_success': 0.8}, 'B': {'success': False, 'partial_success': 0.1}},
          'preference': 'A', 'feedback': 'Policy A feedback: ok; Policy B feedback: fell; Comparison: A'}


@pytest.fixture
def real(tmp_path):
    return TestClient(create_router(tmp_path / 'router', token=TOKEN, institution=INST))


def test_the_real_api_needs_the_token_and_its_institution(real):
    assert real.get('/api/health').status_code == 200                       # health needs no token, as in the real API
    assert real.post('/api/eval/next', json=next_body()).status_code == 401
    wrong = {**AUTH, 'X-Colosseum-Institution': 'Elsewhere'}
    assert real.post('/api/eval/next', json=next_body(), headers=wrong).status_code == 403
    bad = {**AUTH, 'Authorization': 'Bearer nope'}
    assert real.post('/api/eval/next', json=next_body(), headers=bad).status_code == 401
    assert real.post('/api/eval/next', json=next_body(), headers=AUTH).status_code == 200
    assert real.post('/api/eval/next', json=next_body(), headers={**AUTH, 'Origin': 'http://evil.example'}).status_code == 403


def test_assignment_result_abort_and_reset_follow_the_real_shapes(real):
    a = real.post('/api/eval/next', json=next_body(), headers=AUTH).json()
    assert a['track'] == 'open' and a['state'] == 'pending' and a['test'] is True
    assert a['task'] == {'instruction': 'wave the right hand', 'cameras': ['rollout_view'], 'max_steps': None}
    assert [r['side'] for r in a['runs']] == ['A', 'B'] and set(a['x_g1']) == {'A', 'B'}
    assert real.post('/api/eval/next', json=next_body(), headers=AUTH).json()['x_g1'] == a['x_g1']   # a lost reply asks again
    got = real.get('/api/eval/assignments/r0', headers=AUTH).json()
    assert got['id'] == 'r0' and 'x_g1' not in got                             # an open evaluation stays blind
    for bad in ({**RESULT, 'preference': 'C'}, {**RESULT, 'outcomes': {'A': RESULT['outcomes']['A']}},
                {**RESULT, 'outcomes': {x: {'success': True, 'partial_success': 2} for x in 'AB'}}):
        assert real.post('/api/eval/assignments/r0/result', json=bad, headers=AUTH).status_code == 400
    assert real.post('/api/eval/assignments/r0/result', json=RESULT, headers=AUTH).json() == {'state': 'completed'}
    assert real.post('/api/eval/assignments/r0/result', json=RESULT, headers=AUTH).status_code == 200      # same again
    assert real.post('/api/eval/assignments/r0/result', json={**RESULT, 'preference': 'B'}, headers=AUTH).status_code == 409
    assert real.get('/api/eval/assignments/r0', headers=AUTH).json()['state'] == 'completed'
    assert real.post('/api/eval/assignments/nope/result', json=RESULT, headers=AUTH).status_code == 404
    real.post('/api/eval/next', json=next_body('r1'), headers=AUTH)
    assert real.post('/api/eval/assignments/r1/abort', json={'reason': 'x'}, headers=AUTH).json() == {'state': 'aborted'}
    real.post('/api/eval/next', json=next_body('r2'), headers=AUTH)
    assert real.post('/api/eval/reset', headers=AUTH).json() == {'discarded': True}
    assert real.get('/g1/status').json() == {'evaluations': {'done': 1, 'aborted': 2}}


def test_the_real_api_refuses_what_the_real_client_would_not_send(real):
    for key, value in (('robot_id', 'yam'), ('track', 'fine-tuning'), ('instruction', ' '), ('evaluator', ''), ('cameras', [])):
        assert real.post('/api/eval/next', json=next_body(**{key: value}), headers=AUTH).status_code == 400
    plain = next_body()
    del plain['x_g1']
    assert real.post('/api/eval/next', json=plain, headers=AUTH).status_code == 409     # no policies of its own


def colosseum_station(tmp_path, monkeypatch, api, **kw):
    link = ColosseumLink('http://testserver', TOKEN, INST, 'E. Valuator', http=api, retry_s=0.05, **kw)
    r = station(tmp_path, monkeypatch, link)
    wave = {**TAKE, 'instruction': 'wave the right hand'}
    monkeypatch.setattr(Rollout, 'takes', lambda self, *a: [dict(wave)])
    return r, link


def test_station_in_real_mode_sends_only_the_standard_result(tmp_path, monkeypatch):
    api = TestClient(create_router(tmp_path / 'router'), headers=AUTH)
    r, link = colosseum_station(tmp_path, monkeypatch, api)
    seen = []
    orig = link.http.post
    link.http.post = lambda url, **kw: (seen.append((url, kw.get('json'))), orig(url, **kw))[1]
    link.take_now = lambda cid, tid: {'instruction': 'wave the right hand', 'difficulty': 7}   # rated 7 after the run began
    try:
        r.new(TAKE['capture_id'], TAKE['take_id'], 'tester')
        assert r.s['assigned_by'] == 'router'
        asked = next(b for u, b in seen if u == '/api/eval/next')
        assert (asked['robot_id'], asked['track'], asked['instruction'], asked['evaluator'], asked['institution'],
                asked['country'], asked['cameras'], asked['test'], asked['scene']) == (
            'g1', 'open', 'wave the right hand', 'E. Valuator', INST, 'SG', ['rollout_view'], True, link.scene)
        root = finish(r)
        wait_for(lambda: (root / SENT).exists())
        sent = next(b for u, b in seen if u.endswith('/result'))
        assert set(sent) == {'outcomes', 'preference', 'feedback', 'x_g1'}
        assert sent['outcomes'] == {x: {'success': True, 'partial_success': 0.5} for x in 'AB'} and sent['preference'] == 'tie'
        assert sent['feedback'].startswith('Policy A feedback: ') and '; Policy B feedback: ' in sent['feedback'] \
            and sent['feedback'].endswith('Comparison: ')
        assert sent['x_g1']['difficulty'] == 7                                         # the rating as it is when it is sent
        for private in ('fell', 'factors', 'follow'):
            assert private not in json.dumps({k: v for k, v in sent.items() if k != 'x_g1'})
        doc = json.loads((tmp_path / 'router/evaluations' / f'{r.s["id"]}.json').read_text())
        assert doc['state'] == 'done' and 'result' not in doc and doc['api_result']['preference'] == 'tie'
        wait_for(lambda: (root / FILES).exists())                                   # files go the same way as before
        assert json.loads((root / FILES).read_text())['ok']
    finally:
        r.shutdown()


def test_real_mode_waits_for_an_instruction_and_does_not_send_dry_runs(tmp_path, monkeypatch):
    api = TestClient(create_router(tmp_path / 'router'), headers=AUTH)
    r, link = colosseum_station(tmp_path, monkeypatch, api)
    link.take_now = lambda cid, tid: {'instruction': '', 'difficulty': 4}
    try:
        r.new(TAKE['capture_id'], TAKE['take_id'], 'tester')
        root = finish(r)
        assert link.send_pending(r.store.root / 'rollouts') == 1 and not (root / SENT).exists()   # asks again later
        link.take_now = lambda cid, tid: {'instruction': 'wave', 'difficulty': 4}                 # filled in meanwhile
        link.send_pending(r.store.root / 'rollouts')
        wait_for(lambda: (root / SENT).exists() or link.send_pending(r.store.root / 'rollouts') == 0)   # the station's own sender may race this call
        assert json.loads((root / SENT).read_text())['ok']
        assert api.get('/g1/status').json() == {'evaluations': {'done': 1}}
    finally:
        r.shutdown()


def test_real_mode_a_station_pick_is_recorded_as_such_and_a_discard_is_reported(tmp_path, monkeypatch):
    api = TestClient(create_router(tmp_path / 'router'), headers=AUTH)
    def down(request):
        raise httpx.ConnectError('down')
    dead = httpx.Client(base_url='http://testserver', transport=httpx.MockTransport(down))
    r, link = colosseum_station(tmp_path, monkeypatch, dead)
    link.take_now = lambda cid, tid: {'instruction': 'wave', 'difficulty': 4}
    try:
        r.new(TAKE['capture_id'], TAKE['take_id'], 'tester')
        assert r.s['assigned_by'] == 'station'
        root = finish(r)
        link.http = api                                                            # the router comes back
        assert link.send_pending(r.store.root / 'rollouts') == 0
        doc = json.loads((tmp_path / 'router/evaluations' / f'{r.s["id"]}.json').read_text())
        assert doc['state'] == 'done' and doc['assigned_by'] == 'station'
        assert doc['controllers'] == [r.s['map'][x].key for x in 'AB']
    finally:
        r.shutdown()
    r2, link2 = colosseum_station(tmp_path / 's2', monkeypatch, api)
    try:
        r2.new(TAKE['capture_id'], TAKE['take_id'], 'tester')
        r2.discard()
        wait_for(lambda: api.get('/g1/status').json()['evaluations'].get('aborted') == 1)
    finally:
        r2.shutdown()
