"""Evaluations saved with an empty text box wait in <data>/unfinished/ until all three boxes are filled."""
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from colosseum_client.g1_capture import results, unfinished
from colosseum_client.g1_capture.unfinished import add_unfinished_routes, export, import_notes, listing, set_notes
from test_rollout import SCORE, Fake, TAKE, make, run_side, wait_for


class Real(Fake):
    mock = False                                           # a mock evaluation is never held back


def evaluate(tmp_path, monkeypatch, score):
    r = make(tmp_path, monkeypatch, controllers=[Real(1), Real(2)])
    r.new(TAKE['capture_id'], TAKE['take_id'], 'tester')
    for x in 'AB':
        run_side(r, x)
    root = r.s['root']
    out = r.score(score)
    wait_for(lambda: not r.closing.is_alive())
    return r, root, out


FULL = {**SCORE, 'sides': {'A': {**SCORE['sides']['A'], 'observations': 'A walked'},
                           'B': {**SCORE['sides']['B'], 'observations': 'B fell'}}}
DATA = lambda tmp_path: tmp_path / 'data'


def test_an_empty_box_keeps_the_evaluation_in_unfinished(tmp_path, monkeypatch):
    r, root, out = evaluate(tmp_path, monkeypatch, SCORE)           # B has no observations
    rid = out['session']['id']
    assert out['session']['unfinished'] == ['B'] and not (root / 'result.json').exists() and not (root / 'a.mp4').exists()
    done = DATA(tmp_path) / 'unfinished' / rid
    doc = json.loads((done / 'result.json').read_text())
    assert doc['preference'] == 'A' and doc['unfinished'] == {'missing': ['B'], 'at_save': ['B']}
    assert (done / 'a.mp4').is_file() and (done / 'session.json').is_file() and not (done / 'result.pending.json').exists()
    assert not (DATA(tmp_path) / 'rollouts' / rid / 'result.json').exists()
    assert results.evaluations(DATA(tmp_path) / 'rollouts') == []
    assert r._evaluations()[(TAKE['capture_id'], TAKE['take_id'])] == 1       # still counts as evaluated
    r.shutdown()


@pytest.mark.parametrize('score', [FULL])
def test_three_filled_boxes_are_saved_as_before(tmp_path, monkeypatch, score):
    r, root, out = evaluate(tmp_path, monkeypatch, score)
    assert out['session']['unfinished'] is None and (root / 'result.json').is_file()
    assert not (DATA(tmp_path) / 'unfinished').exists()
    r.shutdown()


def test_a_box_with_only_spaces_is_empty(tmp_path, monkeypatch):
    score = {**FULL, 'reason': '   '}
    r, _, out = evaluate(tmp_path, monkeypatch, score)
    assert out['session']['unfinished'] == ['reason']
    r.shutdown()


def test_mock_and_dry_runs_are_not_held_back(tmp_path, monkeypatch):
    r = make(tmp_path, monkeypatch)                                  # Fake controllers are mock
    r.new(TAKE['capture_id'], TAKE['take_id'], 'tester')
    for x in 'AB':
        run_side(r, x)
    root = r.s['root']
    assert r.score(SCORE)['session']['unfinished'] is None and (root / 'result.json').is_file()
    r.shutdown()


def test_notes_complete_an_evaluation_and_move_it_to_rollouts(tmp_path, monkeypatch):
    r, _, out = evaluate(tmp_path, monkeypatch, {**SCORE, 'reason': ''})
    rid, data = out['session']['id'], DATA(tmp_path)
    r.shutdown()
    assert listing(data)[0]['missing'] == ['B', 'reason']
    assert not set_notes(data, rid, {'B': 'it fell over', 'reason': '   '}, 'me')             # one box is still empty
    assert listing(data)[0]['missing'] == ['reason'] and listing(data)[0]['notes']['B'] == 'it fell over'
    assert not set_notes(data, rid, {'B': ''}, 'me') and listing(data)[0]['notes']['B'] == 'it fell over'   # empty never erases
    assert results.evaluations(data / 'rollouts') == []
    assert set_notes(data, rid, {'reason': 'A was steadier'}, 'me')
    assert listing(data) == [] and not (data / 'unfinished' / rid).exists()
    doc = json.loads((data / 'rollouts' / rid / 'result.json').read_text())
    assert 'unfinished' not in doc and doc['reason'] == 'A was steadier' and doc['sides']['B']['observations'] == 'it fell over'
    assert doc['completed_later']['missing_at_save'] == ['B', 'reason'] and doc['completed_later']['via'] == 'station'
    assert results.evaluations(data / 'rollouts') == []                  # a simulator run is saved but not listed
    (data / 'rollouts' / rid / 'result.json').write_text(json.dumps({**doc, 'simulator_only': False}))
    assert [e['id'] for e in results.evaluations(data / 'rollouts')] == [rid]
    with pytest.raises(KeyError):
        set_notes(data, rid, {'B': 'again'}, 'me')


def test_export_never_names_a_policy_and_import_finishes_the_evaluation(tmp_path, monkeypatch):
    r, _, out = evaluate(tmp_path, monkeypatch, SCORE)
    rid, data, usb = out['session']['id'], DATA(tmp_path), tmp_path / 'usb'
    names = [c.name for c in r.controllers] + [c.key for c in r.controllers]
    r.shutdown()
    assert export(data, usb) == 1
    page = (usb / 'data.js').read_text()
    assert rid in page and not any(n in page for n in names)
    assert (usb / 'index.html').is_file() and (usb / rid / 'a.mp4').is_file() and (usb / rid / 'b.mp4').is_file()
    assert export(data, usb) == 1                                      # again: notes.json is not touched
    (usb / 'notes.json').write_text(json.dumps({'version': 1, 'notes': {
        rid: {'A': 'walked', 'B': 'fell', 'reason': 'steadier'}, '20200101-000000-abcd': {'A': 'x'}, 'junk': {}}}))
    assert import_notes(data, usb) == {'finished': [rid], 'partial': [], 'already': [], 'unknown': ['20200101-000000-abcd']}
    doc = json.loads((data / 'rollouts' / rid / 'result.json').read_text())
    assert doc['completed_later']['via'] == 'import' and doc['sides']['A']['observations'] == 'walked'
    assert import_notes(data, usb)['already'] == [rid]                  # importing twice does no harm


def test_the_import_replaces_what_is_typed_in_the_lab(tmp_path, monkeypatch):
    r, _, out = evaluate(tmp_path, monkeypatch, {**SCORE, 'reason': ''})
    rid, data, usb = out['session']['id'], DATA(tmp_path), tmp_path / 'usb'
    r.shutdown()
    set_notes(data, rid, {'B': 'typed in the lab'}, 'me')
    usb.mkdir()
    (usb / 'notes.json').write_text(json.dumps({'notes': {rid: {'A': '', 'B': 'typed at home', 'reason': ''}}}))
    assert import_notes(data, usb)['partial'] == [rid]
    assert listing(data)[0]['notes']['B'] == 'typed at home' and listing(data)[0]['missing'] == ['reason']


def test_routes(tmp_path, monkeypatch):
    r, _, out = evaluate(tmp_path, monkeypatch, SCORE)
    rid, data = out['session']['id'], DATA(tmp_path)
    r.shutdown()
    app = FastAPI()
    add_unfinished_routes(app, data, 'tester')
    c = TestClient(app)
    got = c.get('/api/unfinished').json()
    assert got['count'] == 1 and got['items'][0]['id'] == rid and 'controller' not in json.dumps(got)
    assert c.get(f'/api/unfinished/{rid}/video/A').content == b'mp4'
    assert c.post(f'/api/unfinished/{rid}/notes', json={'B': 'fell'}).json() == {'finished': True}
    assert c.get('/api/unfinished').json()['count'] == 0
    assert (data / 'rollouts' / rid / 'result.json').is_file()
