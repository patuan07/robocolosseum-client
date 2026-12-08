"""Which files made a policy behave as it did, and their checksums, saved with each result.

A controller names its files (model weights, their configs, the code that builds the observations, the deploy binary) in
files(). A policy that is swapped under the same name then shows as another version. Nothing here may stop an
evaluation: a file that cannot be read is recorded as null.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
from pathlib import Path

from .store import sha256

log = logging.getLogger('g1_capture')

_VB = 'vidbench/'
_DL = _VB + 'downloads/trackers_20261207/'
# as sonic-workspace/scripts/trackers/policies.py loads them, relative to the folder that holds sonic-workspace
_TRACKERS = {
    'grit': [_DL + 'grit/sim2real/' + p for p in ('checkpoints/policy.onnx', 'config/g1/tracking.yaml',
                                                  'config/g1/controller.yaml', 'config/g1/bridge.yaml')],
    'heft': [_DL + f'heft/sim2real/config/g1/{n}.yaml' for n in ('tracking', 'controller', 'bridge')],
    'teleopit': [_DL + 'teleopit/checkpoints/track_g1.onnx'],
    'holomotion': [_DL + 'holomotion_v1_5/exported/' + p for p in ('policy.onnx', 'manifest.json')],
    'twist2': [_VB + 'repos/TWIST2/assets/ckpts/twist2_1017_20k.onnx'],
    'protomotions': [_VB + 'repos/ProtoMotions/data/pretrained_models/motion_tracker/g1-bones-deploy/'
                     'compiled_models/unified_pipeline' + s for s in ('.onnx', '.yaml')],
}
# the C++ deploys: binary, models and what configures them, relative to a gear_sonic_deploy folder
DEPLOY_FILES = {
    'sonic': ['target/release/g1_deploy_onnx_ref', 'policy/release/model_decoder.onnx',
              'policy/release/model_encoder.onnx', 'policy/release/observation_config.yaml'],
    'realmimic': ['target/release/g1_deploy_onnx_ref', 'policy/rm86k/policy.onnx',
                  'policy/rm86k/observation_config.yaml', 'policy/rm86k/launch.env'],
}
_cache: dict[tuple, str] = {}


def tracker_files(key: str, root: Path) -> list[Path]:
    """The files of one of the six Python trackers; root is sonic-workspace."""
    base = Path(root).resolve().parent
    files = [base / p for p in _TRACKERS.get(key, ())]
    if key == 'heft':                                     # tracking.yaml says which model
        found = re.search(r'^policy_path:\s*["\']?([^"\'\s#]+)', files[0].read_text(), re.M)
        if found:
            model = files[0].parent / found[1]
            files += [model, model.with_suffix('.json')]
    files += [data for f in files if (data := f.with_name(f.name + '.data')).is_file()]     # weights beside a model
    return files + [Path(root) / 'scripts/trackers' / p for p in ('policies.py', 'refs.py')]


def _digest(path: Path) -> str | None:
    try:
        st = path.stat()
        key = (str(path), st.st_size, st.st_mtime_ns)
        if key not in _cache:                             # some models are over a gigabyte
            _cache[key] = sha256(path)
        return _cache[key]
    except OSError:
        return None


def fingerprint(controller, base: Path) -> dict | None:
    """{'sha256': one value for the whole set, 'files': {path relative to base: sha256}}, or None without files."""
    try:
        paths = controller.files()
        files = {os.path.relpath(p, base): _digest(Path(p)) for p in paths}
    except Exception:
        log.warning('the files of a controller could not be listed', exc_info=True)
        return None
    if not files:
        return None
    whole = ''.join(f'{name} {digest}\n' for name, digest in sorted(files.items()))
    return {'sha256': hashlib.sha256(whole.encode()).hexdigest(), 'files': files}
