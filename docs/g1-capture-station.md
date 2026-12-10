# G1 capture station

Data collection for evaluating humanoid whole-body controllers on a Unitree G1. It records demonstrations from a PICO
headset (body tracking) or from video (uploaded file or webcam), lets the operator cut them into takes, processes
the takes, and compares G1 controllers on the approved ones (blind A/B, in the simulator or on the real G1).

**Capturing never moves the robot. Only the Rollout tab with `--real-robot` does**, after the checks in
[g1-capture-run.md](g1-capture-run.md#evaluating-on-the-real-g1).

## Run

Needs the `gui` extra (FastAPI, uvicorn) and, for video, `ffmpeg` and `ffprobe` on PATH.

```bash
.venv/bin/python -m colosseum_client.g1_capture.server --campaign pilot-1 --operator tuan
# or: colosseum-g1-capture --campaign pilot-1
# open http://127.0.0.1:8780   (bound to 127.0.0.1 only)
```

| option | default | meaning |
| --- | --- | --- |
| `--data` | `~/g1_captures` | data root |
| `--port` | 8780 | |
| `--campaign` | `dev` | pinned into every capture and shown in the header |
| `--operator` | empty | default operator name (editable in the page) |
| `--teleop-python` | `~/sonic/GR00T-WholeBodyControl/.venv_teleop/bin/python` | runs the PICO worker and the preview script |
| `--pico-worker` | `~/sonic/scripts/capture/pico_record.py` | |
| `--pico-preview` | `~/sonic/scripts/capture/pico_preview.py` | |
| `--gemx-python` | `~/sonic/GEM-X/.venv/bin/python` | extracts SOMA joints for the video G1 preview (CPU) |
| `--video-preview` | `~/sonic/scripts/capture/video_preview.py` | `gemx_joints.py` must sit next to it |
| `--gemx-cmd` | GEM-X demo through `~/sonic/scripts/env.sh` | template with `{clip}` and `{out}` |
| `--gpu-min-free-mb` | 7000 | GEM-X waits until this much GPU memory is free (the GPU is shared) |
| `--no-voice` | off | no spoken cues on the laptop speaker |
| `--institution`, `--scene` | empty | saved with every evaluation result |
| `--real-robot`, `--robot-sim`, `--mock-rollout` | off | what the Rollout tab drives (at most one); none: simulator |
| `--camera`, `--no-camera` | RealSense D405 | camera that films runs with `--real-robot` and `--robot-sim` |
| `--router`, `--gemx-remote` | empty, off | see [g1-router.md](g1-router.md) |
| `--recover ID` | empty | reopen an evaluation left unsaved when the station stopped, to score and save it (see [g1-capture-run.md](g1-capture-run.md#if-something-is-wrong)) |

At startup the server records versions into every new capture: git commit and dirty flag of this client, of
`~/sonic` and of `~/sonic/GEM-X`, and the sha256 of `scripts/rm_jump/pico_retarget.py`. A red `*` in the header means
uncommitted changes.

## Flow

1. **Preflight.** Pick PICO or Video. All automatic checks must be green and all manual boxes ticked (ticks are
   remembered for the day in the browser). The GPU check for video is informational because GEM-X queues and waits.
   For PICO, press *Start PICO session* first: the checks need the running worker (link rate, standing check). Do the
   test take (hold A, countdown, hold A) here; the same session continues into Capture. A replay of a recorded `.bin`
   can be started instead of the live headset, for testing without hardware.
2. **Capture.**
   - PICO: state banner (IDLE, countdown 3-2-1, REC with a timer, SAVED), live 3D view (human in blue on the left,
     G1 retarget in orange on the right), event log with the spoken verdicts, buttons Start take, Stop take, Discard,
     Recalibrate, End session. End session finalizes the recording and opens Review.
   - Video upload: choose a file (at least 720p, 25 fps, 1 s). The original is stored untouched and a constant 30 fps
     `work.mp4` is made. Rejected files show the reasons in Review.
   - Video webcam: camera and device picker, dashed framing guide, Record / Stop, and Mark start / Mark end (keys
     `S` / `E`) while recording. Markers become takes (`live-marker`); the recording is uploaded when you stop.
3. **Review.** Trim takes on the timeline, label them, set verdicts, press Process.
   A take can be at most 20 s: longer ones are saved but refused at Process (so they can't be approved) until
   trimmed or split.
4. **Library.** *Approve kept takes* writes `approved.json`. Every kept take must be processed (and not edited since).
5. **Rollout**, **Unfinished**, **Evaluations**, **Leaderboard.** Blind A/B of controllers, the evaluations still
   waiting for text (`unfinished.py`; also exported to a USB review page), the saved results (scores can be edited) and
   win counts. See [g1-capture-run.md](g1-capture-run.md).

### Review keys

| key | action |
| --- | --- |
| Space | play / pause |
| Left / Right | one frame back / forward (pauses first); Shift: one second |
| I / O | set in / out at the playhead |
| Enter | save a new take from I/O, or update the selected take with the marks you set |
| Delete | delete the selected take |
| L | loop the selected take (also the *Play take* button) |
| Esc | deselect (then Enter makes a new take) |

Timeline: click or drag to seek, drag a take edge to change its in/out, click the lower half of a bar to select it.
Take colours: grey pending, green keep, amber redo, red discard. Editing a processed take marks it stale.

Processing: **video** takes go to GEM-X (cut with 1 s context on each side, one take at a time, waits for free GPU
memory). When done the Review tab shows the work video next to the GEM-X overlay, synced
(overlay time = video time minus `processing.clip_start_s`). **PICO** takes run `pico_preview.py` (CPU) and the
Review tab replays `preview.json` in 3D with the joint-limit seconds per limb and tracking gaps.

### Headset mapping (record-only, A/B/X are free)

| gesture | action |
| --- | --- |
| hold A 1 s (idle) | countdown 3-2-1, take starts at "go" |
| hold A 1 s (recording) | stop and save (out = press start minus 0.3 s) |
| hold B 1 s (recording or countdown) | discard the take |
| hold B 1 s (idle) | nothing; discard a saved take from the page |
| hold X 1 s | status read-back |

## Data layout

```
<data>/<capture_id>/            e.g. 20261207-154858-upload-d378
  source.<ext> | source.bin(+.json)   never modified; read-only; sha256 in capture.json
  capture.json   kind, campaign, operator, versions, source sha256, work probe, state, approval
  takes.json     takes: in/out (s and frames), label, category, difficulty (1-10, with difficulty_scale), instruction, flight, verdict, processing, report
  events.jsonl   audit log of the session
  work.mp4       video only, constant 30 fps
  takes/<take_id>/   derived only: clip.mp4, gemx/ (hpe_results.pt, overlays), gemx.log, preview.json
  approved.json  take ids queued for playback, with campaign and versions
<data>/rollouts/<id>/       one finished evaluation: result.json (with `edits` if changed, `completed_later` if its notes came later), run videos, a copy of the requested motion
<data>/unfinished/<id>/     scored but with an empty text box: same files, not counted anywhere until all three boxes are filled
```

Capture states: `recording`, `normalizing`, `ready`, `rejected`, `failed`, `empty`.

## HTTP API (for scripting)

`/api/state`, `/api/preflight?kind=pico|video`, `/api/captures` (+ `/{cid}`, `/source?ext=`, `/live_markers`,
`/takes`, `/takes/{tid}/process`, `/takes/{tid}/preview`, `/approve`), `/api/pico/{start,cmd,stop}`, `/api/rollout/...`,
`/api/results` (+ `/{rid}/edit`), `/api/unfinished` (+ `/{rid}/notes`, `/{rid}/video/{A|B}`), `/media/{cid}/...`
(`work.mp4` and `takes/**` only, with Range), WebSocket `/ws/pico` (latest-only frames at up to 30 Hz, events, stats).

## G1 preview for video takes

After GEM-X finishes a take, two CPU-only steps (never the GPU) build `takes/<id>/preview.json`, the same format as
PICO takes, so the review page shows the human and the G1 side by side with the same joint-limit report:
`gemx_joints.py` (GEM-X venv) turns `hpe_results.pt` into SOMA joint positions, then `video_preview.py` (teleop venv)
builds segment orientations from them and runs `pico_retarget` unchanged. About 3 s for a 4 s clip. If it fails, the
take is still `done` with its overlays and the page shows `preview_error`.

## Not built yet

- No upload to the RoboColosseum Router. `--router` copies results and files to a local stand-in only.
- The Leaderboard rating is an unofficial Bradley-Terry estimate (`results.bradley_terry`), not the RoboColosseum
  DCR, and there is no automatic motion-quality scoring: the person evaluating scores the runs.
- No authentication (local only), no multi-operator locking, no editing of an approved capture's history.
- PICO takes can only be processed after the session is ended; the headset has no haptics, cues are spoken on the laptop.
- Uploads over 4 GB are refused; webcam recording is held in browser memory until Stop.
