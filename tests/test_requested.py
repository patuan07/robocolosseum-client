"""What is kept of a take: a processed result stays fresh unless the trim changes, and each result has its motion."""
import hashlib
import json

import pytest
from test_rollout import TAKE, Fake, make, reaches

from colosseum_client.g1_capture.clips import CLIP
from colosseum_client.g1_capture.router_client import evaluation_files
from colosseum_client.g1_capture.store import Store


def processed_take(tmp_path):
    store = Store(tmp_path / 'data', campaign='test', versions={})
    cid = store.create('upload', operator='op')['capture_id']
    tid = store.add_take(cid, 1.0, 3.0, origin='manual')['take_id']
    store.update_take(cid, tid, processing={'state': 'done', 'stale': False, 'in_s': 1.0, 'out_s': 3.0})
    return store, cid, tid


def test_only_a_different_trim_is_stale(tmp_path):
    store, cid, tid = processed_take(tmp_path)
    stale = lambda **kw: store.update_take(cid, tid, **kw)['processing']['stale']
    assert stale(in_s=1.0, out_s=3.0) is False          # saved again, nothing moved
    assert stale(in_s=1.00001) is False                 # the same once rounded
    assert stale(out_s=2.5) is True
    assert stale(label='wave') is True                  # other edits do not clear it
    assert stale(out_s=3.0) is False                    # back to what was processed


def evaluation(tmp_path, monkeypatch, input='clip'):
    controllers = [Fake(1, duration_s=0.2), Fake(2, duration_s=0.2)]
    for c in controllers:
        c.input = input
    ro = make(tmp_path, monkeypatch, controllers)
    folder = ro.store.root / TAKE['capture_id'] / 'takes' / TAKE['take_id']
    folder.mkdir(parents=True)
    motion = folder / (CLIP if input == 'clip' else 'hpe_results.pt')
    motion.write_bytes(b'the motion')
    take = {'take_id': 't001', 'in_s': 0.0, 'out_s': 2.0,
            'processing': {'hpe': 'hpe_results.pt', 'pad_before_frames': 3}}
    (folder.parent.parent / 'takes.json').write_text(json.dumps([take]))
    ro.new(TAKE['capture_id'], TAKE['take_id'], 'op', input)
    return ro, motion


def run(ro, side):
    ro.reset(side)
    reaches(ro, 'check', side)
    ro.confirm()
    reaches(ro, 'ready', side)
    ro.start()
    reaches(ro, 'done', side)


@pytest.mark.parametrize('input, name', [('clip', 'requested.rawgs.npz'), ('smpl', 'requested.hpe.pt')])
def test_result_keeps_the_requested_motion(tmp_path, monkeypatch, input, name):
    ro, clip = evaluation(tmp_path, monkeypatch, input)
    run(ro, 'A')
    run(ro, 'B')
    ro.score({'sides': {x: {'success': True, 'fell': False, 'follow': 50} for x in 'AB'}, 'preference': 'tie',
              'factors': dict.fromkeys(('speed', 'smoothness', 'safety', 'precision'), 'tie')})
    root = ro.s['root']
    clip.write_bytes(b'rebuilt later')
    result = json.loads((root / 'result.json').read_text())
    assert (root / name).read_bytes() == b'the motion'
    assert result['requested']['sha256'] == hashlib.sha256(b'the motion').hexdigest()
    assert (result['requested']['in_s'], result['requested']['out_s']) == (0.0, 2.0)
    assert f'rollout/{name}' in [name for name, _ in evaluation_files(root, result)]
    assert result['requested'].get('pad_before_frames') == (3 if input == 'smpl' else None)
    ro.shutdown()


def test_motion_rebuilt_between_the_sides_is_refused(tmp_path, monkeypatch):
    ro, clip = evaluation(tmp_path, monkeypatch)
    run(ro, 'A')
    clip.write_bytes(b'rebuilt')
    with pytest.raises(RuntimeError, match='changed since the first run'):
        ro.reset('B')
    assert (ro.s['root'] / 'requested.rawgs.npz').read_bytes() == b'the motion'
    ro.shutdown()
