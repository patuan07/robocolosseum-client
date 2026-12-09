"""Give a router the results this station saved before it used one, so that it counts them when it picks pairs.

    python -m colosseum_client.g1_capture.import_results --data ~/g1_captures --router http://127.0.0.1:8790 --campaign pilot-1

Each result is sent as a pair the station picked by itself, which is what it was. Nothing in <data> is changed except
one router_sent.json beside each result (the same marker the station writes), so a result is never sent twice and the
station uploads the videos and take files by itself the next time it runs with --router and nothing is moving.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import httpx

from .router_client import SENT
from .store import _write_json


def mode_of(result: dict) -> str:
    if result.get('mock'):
        return 'mock'
    return 'real' if result.get('robot') == 'real' else ('robot-sim' if result.get('robot') else 'sim')


def import_results(rollouts: Path, http: httpx.Client, campaign: str, url: str = '') -> dict[str, int]:
    count = {'sent': 0, 'already': 0, 'skipped': 0, 'refused': 0}
    for path in sorted(Path(rollouts).glob('*/result.json')):
        result = json.loads(path.read_text())
        if (path.parent / SENT).exists():
            count['already'] += 1
            continue
        if 'assigned_by' in result or result.get('dry_run'):      # the station sends those itself / not counted
            count['skipped'] += 1
            continue
        group = {'campaign': campaign, 'mode': mode_of(result), 'input': result['input']}
        r = http.post(f'/g1/eval/{result["rollout_id"]}/result',
                      json={**group, 'result': {**result, 'assigned_by': 'station', 'router_group': group}})
        if r.status_code in (400, 409):
            print(f'refused {path.parent.name}: {r.text}')
            count['refused'] += 1
            continue
        r.raise_for_status()
        _write_json(path.with_name(SENT), {'ok': True, 'url': url, 'imported': True})
        count['sent'] += 1
    return count


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--data', type=Path, required=True, help='the station data folder (holds rollouts/)')
    p.add_argument('--router', required=True)
    p.add_argument('--campaign', required=True, help='the --campaign the station runs with')
    a = p.parse_args()
    with httpx.Client(base_url=a.router, timeout=30) as http:
        print(import_results(a.data.expanduser() / 'rollouts', http, a.campaign, a.router))


if __name__ == '__main__':
    main()
