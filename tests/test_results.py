"""Evaluations and Leaderboard tabs: what is read back from saved results."""
import json

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from colosseum_client.g1_capture.results import add_result_routes, evaluations, leaderboard


def save(root, n, a, b, preference, **extra):
    rid = f'20260101-0000{n:02d}-abcd'
    folder = root / rid
    folder.mkdir(parents=True)
    side = lambda key: {'controller': key, 'controller_name': key.upper(), 'follow': 80, 'fell': False,
                        'outcome': 'completed', 'attempts': 1, 'observations': '', 'video': None, 'run_dir': '/private'}
    result = {'rollout_id': rid, 'saved_at': float(n), 'operator': 'op', 'mock': False, 'dry_run': False,
              'simulator_only': False, 'input': 'clip', 'take': {'capture_id': 'c', 'take_id': 't001', 'label': 'wave'},
              'sides': {'A': side(a), 'B': side(b)}, 'factors': {}, 'preference': preference, 'reason': '', **extra}
    (folder / 'result.json').write_text(json.dumps(result))
    return folder


def test_only_saved_real_comparisons_are_listed_newest_first(tmp_path):
    save(tmp_path, 1, 'x', 'y', 'A')
    save(tmp_path, 2, 'x', 'y', 'B', simulator_only=True)
    save(tmp_path, 3, 'x', 'y', 'A', mock=True)
    save(tmp_path, 4, 'x', 'x', 'A', dry_run=True)
    (save(tmp_path, 5, 'x', 'y', 'A') / 'result.json').write_text('{broken')
    open_one = tmp_path / '20260101-000006-abcd'            # not submitted yet: the pair must stay hidden
    open_one.mkdir()
    (open_one / 'session.json').write_text('{"controllers": {"A": "x", "B": "y"}}')
    found = evaluations(tmp_path)
    assert [r['saved_at'] for r in found] == [1.0]          # a simulator run is not listed
    assert '/private' not in json.dumps(found)


def test_difficulty_and_success_are_read_back_and_may_be_missing(tmp_path):
    save(tmp_path, 1, 'x', 'y', 'A')                        # saved before either was asked
    folder = save(tmp_path, 2, 'x', 'y', 'A', take={'capture_id': 'c', 'take_id': 't001', 'difficulty': 6,
                                                    'difficulty_scale': 10})
    result = json.loads((folder / 'result.json').read_text())
    result['sides']['A']['success'] = False
    (folder / 'result.json').write_text(json.dumps(result))
    new, old = evaluations(tmp_path)
    assert old['institution'] == old['scene'] == '' and old['take']['instruction'] is None
    assert (new['take']['difficulty'], new['sides']['A']['success']) == (6, False)
    assert (old['take']['difficulty'], old['sides']['A']['success']) == (None, None)


def test_leaderboard_counts_a_tie_as_half_a_win(tmp_path):
    save(tmp_path, 1, 'x', 'y', 'A')
    save(tmp_path, 2, 'y', 'x', 'B')                        # x again, from the other side
    save(tmp_path, 3, 'x', 'y', 'tie')
    save(tmp_path, 4, 'x', 'z', 'B')
    rows = {r['controller']: r for r in leaderboard(evaluations(tmp_path))}
    assert (rows['x']['wins'], rows['x']['ties'], rows['x']['losses'], rows['x']['win_pct']) == (2, 1, 1, 62.5)
    assert (rows['y']['wins'], rows['y']['ties'], rows['y']['losses']) == (0, 1, 2)
    assert [r['controller'] for r in leaderboard(evaluations(tmp_path))] == ['z', 'x', 'y']


def test_the_unofficial_rating_orders_by_strength_and_stays_finite(tmp_path):
    for n, (a, b, p) in enumerate([('x', 'y', 'A'), ('y', 'z', 'A'), ('x', 'z', 'A'), ('z', 'x', 'B')], 1):
        save(tmp_path, n, a, b, p)
    rows = {r['controller']: r for r in leaderboard(evaluations(tmp_path))}
    assert rows['x']['rating'] > rows['y']['rating'] > rows['z']['rating']         # x never lost, z never won
    assert abs(sum(r['rating'] for r in rows.values()) - 4500) <= 3                  # 1500 is the average
    assert all(0 < r['rating_pm'] < 2000 for r in rows.values())
    save(tmp_path, 5, 'x', 'y', 'tie')
    again = {r['controller']: r for r in leaderboard(evaluations(tmp_path))}
    assert again['x']['rating'] - again['y']['rating'] < rows['x']['rating'] - rows['y']['rating']


def test_a_harder_take_counts_for_more_in_the_rating(tmp_path):
    def board(difficulty):
        root = tmp_path / str(difficulty)
        take = {'capture_id': 'c', 'take_id': 't001', 'difficulty': difficulty, 'difficulty_scale': 10}
        save(root, 1, 'x', 'y', 'A', take=take)
        save(root, 2, 'y', 'x', 'A', take={**take, 'difficulty': 5})
        return {r['controller']: r['rating'] for r in leaderboard(evaluations(root))}
    hard, easy = board(10), board(1)
    assert hard['x'] - hard['y'] > easy['x'] - easy['y']


def test_videos_are_served_only_for_saved_evaluations(tmp_path):
    folder = save(tmp_path, 1, 'x', 'y', 'A')
    doc = json.loads((folder / 'result.json').read_text())
    doc['sides']['A']['video'] = 'a.mp4'
    (folder / 'result.json').write_text(json.dumps(doc))
    (folder / 'a.mp4').write_bytes(b'video')
    open_one = tmp_path / '20260101-000002-abcd'
    open_one.mkdir()
    (open_one / 'a.mp4').write_bytes(b'secret')

    app = FastAPI()
    app.add_exception_handler(KeyError, lambda _r, _e: JSONResponse({}, status_code=404))
    add_result_routes(app, tmp_path)
    client = TestClient(app)
    assert client.get(f'/api/results/{folder.name}/video/A').content == b'video'
    assert client.get(f'/api/results/{folder.name}/video/B').status_code == 404
    assert client.get(f'/api/results/{open_one.name}/video/A').status_code == 404
    body = client.get('/api/results').json()
    assert body['evaluations'][0]['sides']['A']['video'] is True
    assert [r['controller'] for r in body['leaderboard']] == ['x', 'y']


def test_the_label_follows_the_take(tmp_path):
    root, cid = tmp_path / 'rollouts', '20260101-000000-pico-abcd'
    take = {'capture_id': cid, 'take_id': 't001', 'label': 'wave'}
    save(root, 1, 'x', 'y', 'A', take=take)
    shown = lambda: evaluations(root)[0]['take']
    assert shown()['label'] == 'wave'                        # no capture to read: what was saved
    (tmp_path / cid).mkdir()
    now = {'take_id': 't001', 'label': 'two punches', 'instruction': 'Punch twice.', 'created': 0,
           'difficulty': 7, 'difficulty_scale': 10}
    (tmp_path / cid / 'takes.json').write_text(json.dumps([now]))
    assert (shown()['label'], shown()['instruction']) == ('two punches', 'Punch twice.')
    assert (shown()['difficulty'], shown()['difficulty_scale']) == (7, 10)       # re-rated after the evaluation
    assert json.loads(next(root.glob('*/result.json')).read_text())['take']['label'] == 'wave'
    (tmp_path / cid / 'takes.json').write_text(json.dumps([{**now, 'created': 1e12}]))    # the number, reused
    assert shown()['label'] == 'wave'


def test_scores_can_be_edited_and_the_earlier_values_are_kept(tmp_path):
    folder = save(tmp_path, 1, 'x', 'y', 'A')               # an old one: never asked about completion or factors
    app = FastAPI()
    app.add_exception_handler(KeyError, lambda _r, _e: JSONResponse({}, status_code=404))
    app.add_exception_handler(ValueError, lambda _r, e: JSONResponse({'detail': str(e)}, status_code=400))
    add_result_routes(app, tmp_path, 'tuan')
    client = TestClient(app)
    side = {'success': None, 'fell': False, 'follow': 80, 'observations': ''}
    body = {'sides': {'A': dict(side), 'B': dict(side)}, 'factors': {}, 'preference': 'A', 'reason': '', 'why': 'rule'}
    post = lambda **change: client.post(f'/api/results/{folder.name}/edit', json={**body, **change})
    stored = lambda: json.loads((folder / 'result.json').read_text())
    first = stored()

    assert post().json()['detail'] == 'nothing was changed'
    assert post(preference='B', why=' ').status_code == 400
    assert post(preference='C').status_code == 400
    assert post(factors={'speed': 'x'}).status_code == 400
    assert post(sides={'A': {**side, 'fell': None}, 'B': side}).status_code == 400      # an answer cannot be removed
    assert stored() == first

    assert post(sides={'A': {**side, 'success': False}, 'B': side}, preference='B').status_code == 200
    assert post(sides={'A': {**side, 'success': True}, 'B': side}, preference='B', why='again').status_code == 200
    now = stored()
    assert (now['sides']['A']['success'], now['preference']) == (True, 'B')
    assert [e['before'] for e in now['edits']] == [{'A.success': None, 'preference': 'A'}, {'A.success': False}]
    assert (now['edits'][0]['by'], now['edits'][0]['why']) == ('tuan', 'rule')
    assert now['sides']['A']['controller'] == 'x' and now['saved_at'] == first['saved_at']
    listed = client.get('/api/results').json()
    assert len(listed['evaluations'][0]['edits']) == 2
    assert listed['leaderboard'][0]['controller'] == 'y'

    open_one = tmp_path / '20260101-000002-abcd'
    open_one.mkdir()
    assert client.post(f'/api/results/{open_one.name}/edit', json=body).status_code == 404
