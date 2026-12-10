# G1 stand-in router: architecture and flow of `--router`

What `--router` does and how the pieces talk to each other. Commands to start them are in
[g1-capture-run.md](g1-capture-run.md#using-the-stand-in-router-optional).

This is **not** the RoboColosseum Router and does not speak its API. It runs on the same PC, listens on `127.0.0.1` only
and has no authentication. Moving it to a server (AWS) is not built; it is on hold until there is router access.

## The pieces

```
 robot PC
 +--------------------------------------------------------------------------------+
 |  browser (operator page)                                                       |
 |      |                                                                         |
 |  station (server.py, :8780) ---- controllers, kill switch ----> G1 / simulator |
 |      |            ^                                                            |
 |      | outgoing   | outgoing                                                   |
 |      v calls      | calls                                                      |
 |  router (router.py, :8790) <---------------- GEM-X worker (gemx_worker.py)     |
 |      |                                          only with --gemx-remote        |
 |      v                                                                         |
 |  <router data>/  evaluations/  blobs/  jobs/                                   |
 +--------------------------------------------------------------------------------+
```

The router only answers. It never calls the station or the worker, never talks to the robot and never sends joint
values.

| Stays in the station | Goes to the router | Done by the worker |
| --- | --- | --- |
| controllers, kill switch, start/freeze/stop | which two controllers are A and B | GEM-X inference |
| recording, simulator, PICO capture and previews | a copy of each saved result | |
| cutting the clip, G1 preview after GEM-X | a copy of the videos and the take | |
| the original of every file | the GEM-X job queue | |

## Flags

| Station started with | Pair picked by | Results and files copied | GEM-X run by |
| --- | --- | --- | --- |
| neither | station, at random | no | station |
| `--router URL` | router | yes | station |
| `--router URL --gemx-remote` | router | yes | a worker |

`--gemx-remote` without `--router` is refused.

## Flow of one evaluation

```
 station                                          router
    |  New evaluation                                |
    |-- POST /g1/eval/next ------------------------->|  picks the pair, saves it as "open"
    |<------------------------------- {A, B} --------|  (3 s timeout)
    |  runs A and B; operator scores blind           |
    |  Save: writes result.json                      |
    |-- POST /g1/eval/{id}/result ------------------>|  "done"           -> router_sent.json
    |-- HEAD / PUT /g1/files/{sha256} -------------->|  stores contents in blobs/
    |-- POST /g1/eval/{id}/files ------------------->|  names -> sha256  -> router_files.json
    |
    |  Discard instead of Save:
    |-- POST /g1/eval/{id}/abort ------------------->|  "aborted"; best effort, not retried
```

**Assignment.** The station offers the controllers that are available for that input. The router picks the pair compared
least often: first on this take, then the two least-evaluated controllers, then the rarest pair. Which one is A is
random. Evaluations are only balanced against others with the same campaign, mode (`mock`, `real`, `robot-sim`, `sim`)
and input. Open evaluations count; aborted ones and dry runs do not. With fewer than two controllers the router is not
asked.

**Fallback.** If the router gives no usable answer, the station picks the pair at random and the run carries on.
`result.json` then says `"assigned_by": "station"`. The page does not show this. The router may already have saved a pick
if only its reply was late; when the result arrives it records the pair that actually ran, with `"assigned_by":
"station"` and its own unused pick as `router_picked`. A different pair is still refused (409) if the result says the
router assigned it, or if the take differs.

**Sending.** A background thread in the station sends what the router does not have yet: after each save, then every
30 s. It sends all results first, then the files. It does not start while a controller is active or holding the robot,
and a file upload in progress stops when one becomes busy. Only evaluations made with `--router` are sent.

**Files sent:** the rollout videos, `session.json` and the copy of the requested motion (`requested.*`); the recording (`source.*`), `capture.json`, `takes.json`,
`approved.json`, `events.jsonl`; the take folder. Not sent: logs, GEM-X intermediate features (`preprocess/`), and the
robot or simulator run folders in sonic-workspace.

Files are read at upload time. Do not re-trim or reprocess a take before its evaluation has `router_files.json`.

## Flow of one GEM-X job (`--gemx-remote`)

```
 station                          router                              worker
    | Process: cuts clip.mp4         |                                   |
    |-- PUT clip, POST /g1/jobs ---->| queued                            |
    |                                |<---------- POST /g1/jobs/claim ---| only if >= 7 GB GPU free
    |                                | running -------- the job -------->|
    |-- GET /g1/jobs/{id} (2 s) ---->|<---------- GET clip --------------| runs GEM-X (2 attempts)
    |                                |<---------- heartbeat (10 s) ------|
    |                                |<---------- PUT outputs, finish ---|
    |<------------- done ------------| done / failed                     |
    | GET outputs into takes/<id>/gemx/, then overlays and G1 preview    |
```

| What happens | Result |
| --- | --- |
| no worker running, or its GPU is full | take stays `queued` |
| no heartbeat for 60 s | job goes back in the queue; after the second claim it fails |
| station cannot reach the router for 2 min | take fails; press Process again |
| job cancelled or given to another worker | the worker kills its GEM-X process |

The station never falls back to running GEM-X itself. Restarting the station abandons a job in progress. The worker does
not know whether a robot run is active, so do not process takes during a SONIC or realmimic run.

## Router storage and API

`--data` (default `~/g1_router`):

- `evaluations/<rollout id>.json`: assignment, then result, then file list
- `blobs/<sha256>`: file contents, each stored once
- `jobs/<job id>.json`: one GEM-X job

| Route | Used by | Purpose |
| --- | --- | --- |
| `POST /g1/eval/next` | station | assign the pair (asking again gives the same answer) |
| `POST /g1/eval/{id}/result`, `/abort`, `/files` | station | save, discard, list files |
| `POST /g1/eval/{id}/hold` | station (not called yet) | mark an `open` evaluation `held` (unfinished); counts for pairing like `open`; the result makes it `done`, abort discards it |
| `HEAD`, `PUT`, `GET /g1/files/{sha256}` | both | file contents, checked against the checksum on upload |
| `POST /g1/jobs`, `GET /g1/jobs/{id}`, `POST .../cancel` | station | queue, watch, cancel |
| `POST /g1/jobs/claim`, `.../heartbeat`, `.../finish` | worker | take and complete a job |
| `GET /g1/status` | anyone local | counts of evaluations by state |

Requests with an `Origin` header or a non-loopback host name are refused, so a web page cannot call it.

## Code

All in `src/colosseum_client/g1_capture/`:

| File | Contents |
| --- | --- |
| `router.py` | the router: pair picking, records, files, job queue |
| `router_client.py` | station side: assignment, sending results and files |
| `rollout.py` | where an evaluation asks, saves and discards (and `recover`) |
| `import_results.py` | one-off: sends results saved before the router was used |
| `gemx_remote.py` | station side of a GEM-X job |
| `gemx_worker.py` | the worker |
| `media.py` | `GemxQueue`: local or remote GEM-X |

Tests: `tests/test_router.py`, `tests/test_gemx_remote.py` (fake GEM-X).

## Unfinished evaluations

An evaluation saved with an empty text box waits in `<data>/unfinished/` (see
[g1-capture-run.md](g1-capture-run.md#scoring-now-writing-later-the-unfinished-tab)) and is **not sent**. At the router
it stays `open`, which still counts for pairing, so the take and pair are not offered again. When the last box is filled
the result moves to `rollouts/` and the next send loop (within 30 s) delivers it and its files like any other. A
discarded evaluation is aborted as before.

## Known limits

- A result the router refuses is marked `"ok": false` in `router_sent.json`; it and its files are not sent again.
- An evaluation that is never saved, or whose discard did not reach the router, also stays `open`.
- The API never reveals an open assignment, but the router's data folder does. Do not open it while scoring.
- Results made before `--router` was used are not sent by the station. `import_results` (see
  [g1-capture-run.md](g1-capture-run.md#using-the-stand-in-router-optional)) sends them once, as pairs the station
  picked, and the station then uploads their files like any other.
- Scores edited after the router received a result are not sent again.
- The router keeps a second copy of the files, so it needs disk space.
- No authentication or encryption; same PC only.

## Not yet tested

Real GEM-X through the worker, a run with simulator or robot controllers while connected to the router, and clicking
through the page. Tests and trial runs used mock controllers and a fake GEM-X.
