"""The camera that films robot rollouts: the recorder with ffmpeg's test picture, and when a rollout films."""
import shutil
import subprocess
import time

import pytest
from test_rollout import TAKE, Fake, make, reaches, side, wait_for

from colosseum_client.g1_capture import rollout as rollout_module
from colosseum_client.g1_capture.camera import Camera

pytestmark = pytest.mark.skipif(not (shutil.which('ffmpeg') and shutil.which('ffprobe')), reason='needs ffmpeg')
PICTURE = ['-re', '-f', 'lavfi', '-i', 'testsrc=size=640x480:rate=30']


def seconds(path) -> float:
    return float(subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0',
                                 str(path)], capture_output=True, text=True, check=True).stdout)


@pytest.fixture
def camera():
    cam = Camera(source=PICTURE)
    deadline = time.monotonic() + 10
    while not cam.status()['ok']:
        assert time.monotonic() < deadline, cam.status()
        time.sleep(0.05)
    yield cam
    cam.close()


def test_video_lasts_as_long_as_it_was_filmed(camera, tmp_path):
    film = camera.record(tmp_path / 'a.mp4')
    assert camera.status()['recording'] and camera.frame().startswith(b'\xff\xd8')
    time.sleep(2)
    assert camera.finish(film, 1.0) == ''
    assert 2.7 < seconds(tmp_path / 'a.mp4') < 3.3
    assert not camera.status()['recording'] and not list(tmp_path.glob('*.part.mp4'))


def test_missing_camera_is_reported(tmp_path):
    cam = Camera('/dev/video-not-there')
    time.sleep(0.2)
    assert not cam.status()['ok'] and 'not there' in cam.status()['error'] and cam.frame() is None
    with pytest.raises(RuntimeError):
        cam.record(tmp_path / 'a.mp4')
    cam.close()


# ---------------------------------------------------------------- when a rollout films
class RobotFake(Fake):
    robot = 'sim'
    reset_pad_s = 0.0

    def engage(self, cancel):
        pass

    def holding(self):
        return self.active

    def video(self, out):
        return False


def robot_rollout(tmp_path, monkeypatch, camera):
    monkeypatch.setattr(rollout_module, 'FILM_AFTER_S', 0.2)
    ro = make(tmp_path, monkeypatch, [RobotFake(1, duration_s=1.0), RobotFake(2, duration_s=1.0)])
    ro.camera = camera
    ro.new(TAKE['capture_id'], TAKE['take_id'], 'op')
    return ro


def run_a(ro):
    ro.reset('A')
    reaches(ro, 'check')
    ro.confirm()
    reaches(ro, 'ready')
    ro.start()


def test_films_from_start_until_after_the_run(camera, tmp_path, monkeypatch):
    ro = robot_rollout(tmp_path, monkeypatch, camera)
    ro.reset('A')
    reaches(ro, 'check')
    ro.confirm()
    reaches(ro, 'ready')
    assert not camera.status()['recording']
    ro.start()
    assert camera.status()['recording']
    wait_for(lambda: side(ro)['video'] == 'ready', 20)
    assert not camera.status()['recording'] and ro.video_path('A').exists() and side(ro)['note'] == ''
    ro.shutdown()


def test_stop_mid_run_keeps_the_video(camera, tmp_path, monkeypatch):
    ro = robot_rollout(tmp_path, monkeypatch, camera)
    ro.s['map']['A'].duration_s = 30.0
    run_a(ro)
    reaches(ro, 'running')
    time.sleep(1)
    ro.stop()
    wait_for(lambda: side(ro)['video'] == 'ready', 20)
    assert side(ro)['outcome'] == 'stopped' and 1.0 < seconds(ro.video_path('A')) < 2.5
    ro.shutdown()


def test_run_without_camera_goes_ahead_and_says_so(tmp_path, monkeypatch):
    ro = robot_rollout(tmp_path, monkeypatch, Camera('/dev/video-not-there'))
    run_a(ro)
    assert 'NOT RECORDING' in side(ro)['note']
    wait_for(lambda: side(ro)['video'] == 'failed', 20)
    assert side(ro)['state'] == 'done' and 'No video' in side(ro)['note']
    assert ro.public()['camera']['ok'] is False
    ro.shutdown()
