# Running the G1 capture station on this PC

## Start

```bash
cd /home/lab008/workspace/tuan/robocolosseum/robocolosseum-client
```

```bash
.venv/bin/python -m colosseum_client.g1_capture.server --campaign pilot-1 --operator tuan --data /home/lab008/workspace/tuan/g1_captures
```

Open <http://127.0.0.1:8780> in Chrome **on this PC**. Keep the terminal open; `Ctrl+C` stops the station.

- `--campaign` is a name stored with every recording, e.g. `pilot-1`.
- `--operator` is who is recording. It can also be changed at the top of the page.
- `--institution` (where this station is) and `--scene` (one sentence on the robot's surroundings) are saved with every
  evaluation result. Set them when you start the station.
- `--data` is where recordings go. Without it they go to `~/g1_captures`.

## PICO status and deleting recordings

The banner in Preflight and Capture shows **IDLE - WAITING FOR RECORDING** when headset data is arriving, and
**NO HEADSET DATA** or **NO BODY TRACKING** (red) when it is not. There is no required test take: any take made while a
session runs is saved, so a practice take has to be discarded (**Discard** in Capture for the last one, or set it to discard in Review).

**Delete** in Library removes a whole recording from the station. Its folder is moved to `.trash` inside the data
folder; delete it there to free the disk space.

## From another computer

The station only accepts connections from this PC. From a laptop, tunnel to it over SSH and then open the same
address on the laptop:

```bash
ssh -L 8780:127.0.0.1:8780 lab008@<this-pc-address>
```

A phone video has to be copied to the computer whose browser you use (USB cable, or any file transfer), then chosen
in the Capture tab.

## Replay an approved take in the simulator

Video takes only (not PICO yet). **Simulator only: this has not been tried on the real robot.** The G1 must not be
needed for any of it, and the script refuses a deploy that is not on loopback.

Run these from the SONIC workspace:

```bash
cd /home/lab008/workspace/tuan/sonic-workspace
```

1. Offline report, needs no sim. Without a take path it picks the latest approved one:

```bash
bash scripts/capture/replay_sim.sh --check
```

2. Clear any old session, then start the simulator. No other sim or deploy may be running on this PC:

```bash
bash scripts/teleop.sh down
```

```bash
bash scripts/teleop.sh sim --clip
```

3. When it says the kill switch is armed, replay:

```bash
bash scripts/capture/replay_sim.sh
```

It drops the sim's support band, switches streaming on while sending a standing pose, blends into your take over
2 s, plays it, blends back over 3 s and switches streaming off. `Ctrl+C` goes back to the standing pose first.
Run it again to replay. Finish with `bash scripts/teleop.sh down`.

To choose a take, give its folder: `<data>/<capture_id>/takes/<take_id>`. For recordings kept somewhere other than
`/home/lab008/workspace/tuan/g1_captures`, use `--data <folder>`. A processed sample (a wave) to try first:

```bash
bash scripts/capture/replay_sim.sh --data /home/lab008/workspace/tuan/g1_captures_demo
```

The torso is kept upright and the robot does not turn, because one camera estimates both poorly. `--max-lean 10`
or `--free-heading` change that; try them in the sim only.

## G1 clips (what most controllers are given)

Approving a capture also builds a 50 Hz G1 joint clip for each approved take, in the background, one at a time, on the
CPU. A video take needs about a minute (the processing pad is cut off); a PICO take is converted between its in and out
times. The clip starts with 4.5 s of standing and blending into the first pose. The **G1 clip** column in Library shows
progress, failures and warnings, and has **Build** / **Retry**. Editing a take's in or out time makes its clip out of
date.

- **PICO takes:** the wearer must be standing straight at the in point. There is no smoothing or speed limit. A warning
  says so if the clip starts with the pelvis tilted.
- Files: `takes/<id>/clip.rawgs.npz` (the clip), `g1clip.json` (state), and for video takes `g1.csv`.

## Rollout tab: blind A/B of controllers

Without `--real-robot` the station is simulator only and nothing in this tab can reach a robot. For the real G1 see
**Evaluating on the real G1** below.

The station answers only its own page at `127.0.0.1` or `localhost` (also through `ssh -L`); requests from any other
web page, including another one on this PC, are refused.

**For the person evaluating:**

1. Open **5 Rollout**. A take is already selected (the one with the fewest saved evaluations). Watch its video and the
   preview of the robot motion. **Use a different video** lists the others. If the motion has no difficulty yet, rate
   it from 1 (very easy) to 10 (very hard) before you start; every result keeps a copy.
2. Press **Start evaluation**. Two controllers are assigned to Policy A and Policy B at random, and Policy A gets
   ready by itself.
3. The card shows where the run is: **Default pose → Start pose → Rolling policy → Done**. Press **▶ Start Policy A**, then confirm
   in the box that appears. FREEZE is under it; the round STOP button stays at the lower left.
   - The policy is loaded while getting ready, before Start.
   - **Getting into the start pose** (about 4.5 s after Start): the robot stands, then moves to the first pose. Do not
     judge this part.
   - **Rolling policy**: the motion itself. The seconds and the bar count only this part.
   - **Returning to default pose**: after the motion. The run video contains all three parts.
4. **Done** says whether the run ended standing, and shows its video. Press **Next: get Policy B ready** and repeat.
5. Press **Score both runs**: whether it completed the motion, fell or not, 0–100 for following the motion, notes, four
   comparisons, which was better and why. **Submit and reveal** names A and B.

**Run this policy again** repeats a side and replaces its recording. A completed or ended run finishes in the default
pose; a stopped or failed one does not. In the SONIC and realmimic simulator the robot is damped when its simulator is
closed afterwards (the recording is only written then), which the video does not show.

A and B always get the same kind of input. It can be changed under **Use a different video**:

| Input | Controllers | Takes |
| --- | --- | --- |
| G1 joint clip | GRIT, HEFT, Teleopit, HoloMotion, TWIST2, ProtoMotions, SONIC, realmimic | video and PICO |
| SMPL from video (SONIC) | SONIC only, so it is always a **DRY RUN** (A and B are the same) | video |

| Controller | How it runs | Reset takes |
| --- | --- | --- |
| The six Python trackers | one host process with all six loaded, MuJoCo in the same process, CPU | a few seconds |
| SONIC and realmimic (G1 clip) | C++ deploy in Docker plus a simulator, started fresh at each reset | about 40 s |
| SONIC (SMPL) | `teleop.sh` deploy plus simulator, started fresh at each reset | about a minute |

- The host processes start when an evaluation is created and exit when it is saved or discarded. The tracker host uses
  about 3 GB of RAM while it runs.
- If A or B is SONIC or realmimic, **both** sides' resets are padded to 45 s, so the wait does not say which side it
  is. It does say that one of the two is a Docker controller.
- No other simulator or deploy may be running on this PC. The station holds vidbench's simulator lock while its Docker
  or SMPL simulator is up, only shuts down what it started itself, and refuses a deploy that is not on loopback.
- For UI work without a simulator, start the server with `--mock-rollout`.

**FREEZE, Resume, End run**

| | G1 clip controllers | SONIC (SMPL) |
| --- | --- | --- |
| FREEZE | the reference blends in 1 s to standing legs under the current waist and arms, and stays there | like the PICO A button: SONIC's standing planner balances, arms held where they were |
| Resume | 2 s back to the last **steady** frame at or before where the take was left, so a short stretch may play again | arms go down, then it blends back to where the take stopped (a few seconds) |
| End run | 2 s to the standing pose | arms go down, robot stands |

None of the controllers is told where it is on the floor, so a long freeze can drift and the robot does not walk back.

- **STOP** (round button, or `Esc`): motors to damping (kp=0, kd=8, zero torque) and the robot collapses; the collapse
  is in the video. It also works while a reset is still loading. **Run this policy again** to go again. If the page says STOP was
  not confirmed, run `bash scripts/teleop.sh down` in sonic-workspace for the SMPL controller, or `docker kill
  g1-rollout-deploy` for SONIC or realmimic with a G1 clip.
- **Page lost** (no visible station page heard from for 3 s: closed, hidden, minimised or disconnected): the run
  **freezes**; it is never collapsed automatically. Any other visible station page also counts as watching.
- **If the station dies:** the tracker host and the Docker controllers shut themselves down. The SMPL player freezes
  after 2 s and its simulator stays up (`bash scripts/teleop.sh down`). `Ctrl+C` on the station shuts everything down.
- **Falls do not stop the run.** A controller that fails the task is left to fail; you decide when to press STOP, and
  you record "Did it fall?" when scoring. The simulator does not put a fallen robot back on its feet.
- If the controller exits, the run ends as failed. If only the program sending the take stops, the page says so and
  waits for you to press STOP.
- In the simulator, videos are rendered from its joint log after each run (not a live view). On the robot they come
  from the camera (below).

Saved under `<data>/rollouts/<id>/`: `result.json` (scores, preference, reason, controllers, freeze/stop times),
`a.mp4`, `b.mp4`, `a.npy`, `b.npy` (simulator qpos), `requested.rawgs.npz` (a copy of the G1 clip the controllers were
given; `requested.hpe.pt` for SMPL input), and `session.json` and `server.log`, which **name the controllers**:
do not open them while scoring. If any of the three text boxes is empty at save, the evaluation goes to
`<data>/unfinished/<id>/` instead (see [Scoring now, writing later](#scoring-now-writing-later-the-unfinished-tab)).

To add a controller, subclass `Controller` in `g1_capture/controllers.py` and add it to `real_controllers()`.

**What the controllers need on this PC** (read, never changed): vidbench's environments `envs/core` (clip building) and
`envs/protomotions` (tracker host), its policy weights and `adapters/common` helpers; the SOMA retargeter environment;
and for SONIC and realmimic the `g1-deploy-dev` Docker image, TensorRT, the two deploy builds and
`supermimic/deploy/sonic/sonic_sim.py`.

## Evaluating on the real G1

**The direct takeover from one policy to the next is new on the robot** (first used on 2026-12-09). Keep the gantry rope
on and the e-stop in hand.

**Nothing stops a robot that is falling.** This is deliberate: the evaluation has to show it. No tilt or joint-speed
watchdog, no limit on what the policy asks for, no temperature trip, no limit on which clip may be run. A person stops
it.

Do not start unless all of this is true:

- The lab lead has given an explicit OK.
- A person holds a **physical e-stop** that works without the browser, the station and this PC. The red STOP button is
  not one.
- The G1 is on the gantry, and the PC has its `192.168.123.x` link (`nmcli con up g1-robot`).
- No other simulator or deploy is running on this PC.

All eight clip controllers are offered. SONIC and realmimic run in `rm-sonic-safe/gear_sonic_deploy`; GRIT, HEFT,
Teleopit, HoloMotion, TWIST2 and ProtoMotions run in `scripts/trackers/tracker_deploy.py` on this PC's CPU. Two are
assigned blind, so you do not know which one is about to run. All eight have saved runs on the robot.

**1. Rehearse the take** (optional: it tells you what to expect and blocks nothing). In `sonic-workspace`:

```bash
GR00T-WholeBodyControl/.venv_sim/bin/python -B scripts/trackers/real_host.py rehearse --take <data>/<capture_id>/takes/<take_id>
```

It runs the clip in the simulator on all eight (about 8 minutes; `--key heft` for one), says which fell or went outside
the usual limits, and writes `rehearsal_<controller>.json` next to the clip. The clip file (`clip.rawgs.npz`) must
exist: it is built when the take is approved.

**2. Practise the buttons** without the robot: start the station with `--robot-sim` instead.

**3. Start the station for the robot** (stop the one that is already running first):

```bash
.venv/bin/python -m colosseum_client.g1_capture.server --campaign pilot-1 --operator <name> --data <data> --real-robot
```

**4. First policy on a limp robot:**

| Press | What the robot does | You |
| --- | --- | --- |
| **Get Policy ready**, tick the checklist | goes **limp**, then its joints move to the standing pose | hold clear, be ready for its weight |
| **Give Policy control** | the policy takes the joints and stands | feet flat on the floor, rope just slack first. In the air it jerks violently |
| **▶ Start Policy** | follows the motion, then stands again | watch; FREEZE or STOP when needed |
**5. Every policy after that takes over from the one holding the robot. No release, no gantry:**

When a run completes or you end it, the other policy of the pair **loads by itself** (if it has not run yet). Nothing
moves until you give it control. Meanwhile the finished run's video is on the same screen, and **Back to Policy A** puts
the loaded one away so you can run A again or discard. A run ended by STOP or a failure loads nothing: the robot is
limp.

A policy on the robot is ready as soon as it has loaded: the wait is **not padded**. SONIC and realmimic load more slowly
than the other six, so a long wait hints that one of those two is coming. Note it if a result depends on blinding.

On the scoring screen, **Submit and load next** saves the scores, starts an evaluation of the suggested motion and
loads its Policy A. The names you just scored are shown above it. It is offered while a policy holds the robot. Use
**Submit and reveal** to pick another motion yourself. A motion with no difficulty rating is not started: rate it first.

| Press | What the robot does | You |
| --- | --- | --- |
| nothing (Policy B), or **Get Policy ready**, then **Yes: set up** (a new evaluation) | stays standing, held by the policy in control, while the next one loads | check it is on its feet |
| **Give Policy control** | the old policy is switched off and the new one takes the joints and stands | watch; no question box here |
| **▶ Start Policy** | follows the motion, then stands again | watch; FREEZE or STOP when needed |

This also works from one evaluation to the next: score, **Next evaluation**, **Start evaluation**, **Get Policy A
ready**. The robot stays held while you score and choose.

**Release robot** is in the right-hand column, under the camera, whenever a policy program is up. It damps the joints,
so the robot **sags**: take its weight on the gantry first. Use it when the robot has fallen or cannot get up, and when
you are finished. It is refused while the robot is moving (use STOP). While the next policy is still loading it works
as STOP, and that run has to be set up again. **Discard evaluation** does not release the robot.

Nothing checks that the robot is on its feet before a takeover: that is your answer to the question.

- **STOP / Esc** kills the deploy and damps the joints. Damping is not a power cut.
- **FREEZE** stands still with the arms held. A hidden or closed page freezes the run by itself.
- A fall does not stop a run: you decide. A run ends by itself only if the controller can no longer work (robot state
  lost for 0.5 s, output that is not a number, a stalled or crashed process); the joints are then damped and the page
  says the robot is not being held.
- **If the station closes or dies while a policy has the robot**, the deploy keeps running and holds it standing.
  Support the robot, then `bash scripts/g1_kill.sh` in `sonic-workspace`, or the remote e-stop. Look at what is running with `tmux -L g1eval attach`; remove what is left over with
  `tmux -L g1eval kill-server` **only once the deploy has ended**.
- Joint states, deploy and kill-switch logs of each run
  are kept in `sonic-workspace/run/rollout_real/<time>_real_<controller>/` (the folder name says which controller: do
  not look while scoring).

**The camera** (RealSense D405, colour only, 640x480; `--real-robot` and `--robot-sim`)

- The live view stays in the right-hand column on every screen of the Rollout tab (on top in a narrow window). Check
  the framing there before **Start evaluation**.
- It films each run from the moment you confirm **Start Policy** until 1 s after the run ends, however it ends
  (completed, ended, STOP or controller failure). Saved as `a.mp4` and `b.mp4` in `<data>/rollouts/<id>/`, and shown
  after the run and on the score screen. **Run this policy again** replaces the video.
- No picture means a red **NO CAMERA** box with the reason, and the Start button reads **... without video**. It never
  blocks a run. If the camera drops out during a run, the page says the video is incomplete.
- Try: replug its USB cable (it reconnects by itself), and close `realsense-viewer` or anything else using it. The
  station keeps the camera open while it runs.
- `--camera /dev/videoN` picks another camera (it must offer 640x480 YUYV); `--no-camera` turns filming off.
- The videos show the lab and whoever is in it. With `--router` they are uploaded to the router.

## What a saved result records for later use

Besides the scores, `rollouts/<id>/result.json` has:

- `take.instruction`: the task sentence. Type it above **Start evaluation** or in the Takes table; it stays on the take.
  It is not required.
- `institution`, `scene`: from the flags of the same names; empty if not given.
- `sides.A.checkpoint` and `sides.B.checkpoint`: the SHA-256 of each file of the policy (weights, configs, deploy binary
  or tracker code) and one `sha256` over the set. The same name with another `sha256` is another version. A file that
  could not be read is `null`. The list is in `checkpoints.py`; a policy that gets new files must be added there.

The Leaderboard still counts by policy name, whatever the version.

## Evaluations and Leaderboard tabs

Views of the saved evaluations (`<data>/rollouts/<id>/result.json`). Only runs on the **real G1** are listed and
ranked; simulator, mock and dry runs are left out (a simulator run is still saved, it just does not show here), and an
evaluation appears only after its scores are submitted, so an open one stays blind.

- **Evaluations**: every comparison, newest first, with search and a filter by pick. Selecting one shows both policies,
  the scores, notes and videos (**Play both**). Older results have no difficulty or completion answer.
  A take's label, instruction and difficulty show as they are now in Review, so re-rating a take corrects its earlier evaluations too (`result.json` keeps what they were when saved).
- **Edit scores** (at the top of a selected evaluation) corrects completion, fell, followed, observations, the
  comparisons, the overall pick and the note. A reason is required. Which policies ran, the take and the videos cannot
  be changed. `result.json` gets the new values plus `edits`: when, who (the station's `--operator`), why and the
  replaced values. The policy names are known by then, so an edit is not a blind score. A router that already received
  the result keeps the old version.
- **Leaderboard**: wins, ties, losses and win % per policy, from the overall preference. A tie counts as half a win.
  The order is by win %. **Rating (unofficial)** is a Bradley-Terry estimate with a rough ± range: 1500 is average, a tie
  is half a win, a comparison counts by difficulty (difficulty / 5.5, so harder takes count more; an unrated take counts
  as 1), and each input is rated only against others given that input. It is **not** the RoboColosseum rating, whose
  priors and fitting method are not published. With a handful of comparisons per policy the ± is several hundred
  points: read it as a trend. Success/failure and the sub-scores are not used.

## Scoring now, writing later (the Unfinished tab)

Lab time is short, so the text can wait. Score each evaluation blind as usual (completed, fell, followed, the four
comparisons, the overall pick) and leave the three text boxes ("What did A do?", "What did B do?", "Why this
preference?") empty, or fill only some. Press **Submit and load next**.

- **Any empty box** at save: the evaluation is written to `<data>/unfinished/<id>/` (scores, videos, `session.json`),
  not to `rollouts/`. It is **not** in Evaluations, the Leaderboard, the site export or the results sent to the router.
  The Rollout page says so after saving. `server.log` stays in `rollouts/<id>/` (the controller holding the robot is
  still writing to it); the scores are kept in `result.pending.json` until the move is done. Mock and dry runs are not
  held back.
- **It still counts for pairing.** The router (or the station) treats it as evaluated, so the same take and pair are not
  offered again. At the router it stays `open` until the result is sent.
- **All three boxes filled**: it moves to `rollouts/<id>/`, `result.json` gets `completed_later` (when, who, how
  (`station` or `import`) and which boxes were empty at save), and it appears in Evaluations; the router link sends it
  within about 30 s. `rollouts/` only ever holds finished evaluations. Evaluations saved before this existed stay where
  they are.
- Every box must be filled. There is no "nothing to add" option.

**At the lab: Unfinished tab.** Lists them (count in the tab title). Policy names are never shown. Each has both videos,
the scores and the three boxes; *Save notes* writes the boxes you filled (an empty box never erases a saved one) and
moves the evaluation once all three are filled. A warning at the top reminds you to **import notes written at home
before filling anything in here**, because an import replaces what is typed here.

**At home: the review folder.**

```bash
# in the lab: write the folder onto the USB stick (videos, scores, index.html; no policy names)
.venv/bin/python -m colosseum_client.g1_capture.unfinished export /media/<usb>/notes --data ~/g1_captures
# at home: copy the folder off the stick, open index.html in the browser, fill the boxes (partly is fine)
# back in the lab: with the folder plugged in
.venv/bin/python -m colosseum_client.g1_capture.unfinished import /media/<usb>/notes --data ~/g1_captures --by tuan
```

`index.html` shows existing notes first. Press **Choose this folder** once and `notes.json` is written into the folder as
you type (Chrome, Edge). Brave may have this switched off (`brave://flags/#file-system-access-api`; not verified): then
the button is hidden or does nothing, so use **Download notes.json** now and then and drop the file into the folder. Notes
are also kept in that browser's local storage. Exporting again never touches `notes.json`.

Import prints how many were finished, how many still miss a box (listed), ones already in `rollouts/` and ones it does not
know. Text from the folder **overwrites** what is in the lab copy; empty boxes never erase.

Not tested on a real run or in Brave itself, only with scratch data and the station in mock mode.

## If something is wrong

| You see | Do this |
| --- | --- |
| G1 clip column says `failed` | Read the line under it, fix the cause, press **Retry** |
| `address already in use` | The station is already running (just open the page), or add `--port 8782` and use that port |
| Header says `server unreachable` | The terminal was closed. Start it again; saved recordings are still there |
| Processing says `waiting for GPU` | Someone else is using the GPU. It starts by itself when 7000 MB are free. Do not stop their process |
| Processing says `failed` | Read `<data>/<capture_id>/takes/<take_id>/gemx.log`, then press Process again |
| Red names with `*` in the header | Code with uncommitted changes. It is recorded with the data; tell whoever maintains the station |
| The station was stopped before you saved an evaluation | Start it again with the same options plus `--recover <id>`, where `<id>` is the folder in `<data>/rollouts/` whose `session.json` says `"phase": "open"`. See below |

### Saving an evaluation left open

An evaluation is kept in `rollouts/<id>/session.json` while it is open, but the station does not reopen it by itself.
`--recover <id>` reopens it on the Rollout tab so you can score and save it, or discard it:

```bash
.venv/bin/python -m colosseum_client.g1_capture.server --campaign pilot-1 --operator <name> --real-robot --router http://127.0.0.1:8790 --recover <id>
```

It is refused unless both runs finished with a video, the station has both controllers, it is not a dry run, and it was
made by a station of the same kind (mock or not). It does not start anything and does not move the robot. The policy
files are fingerprinted when you recover, not when they ran, and the evaluation's `server.log` says so. The page stays blind, but the folder name
and `session.json` contain the policy names: do not open them before you have scored. Only one evaluation can be open,
so recover before starting a new one.

For options and the data layout, see [g1-capture-station.md](g1-capture-station.md).

## Using the stand-in router (optional)

Architecture, flow and limits: [g1-router.md](g1-router.md).

The router picks the A/B pair (least compared first) and keeps a copy of each result. It is local only, has no
authentication and is not the RoboColosseum Router. Start it in its own terminal, then add `--router` to the station:

```bash
.venv/bin/python -m colosseum_client.g1_capture.router --data ~/g1_router
```

```bash
.venv/bin/python -m colosseum_client.g1_capture.server --campaign pilot-1 --operator <name> --router http://127.0.0.1:8790
```

If the router is down, the station picks the pair itself (`"assigned_by": "station"` in `result.json`; the page does not
say so) and sends the result later. `router_sent.json` next to a result marks it as handled. Without `--router` nothing changes. Only evaluations made with `--router` are sent.

To give the router the evaluations saved before you used it, so that it counts them when it picks pairs (otherwise a
policy that was compared less often looks new to it and is not favoured):

```bash
.venv/bin/python -m colosseum_client.g1_capture.import_results --data ~/g1_captures --router http://127.0.0.1:8790 --campaign pilot-1
```

Use the `--campaign` the station runs with. It sends each result without a router mark as a pair the station picked by
itself, skips dry runs, and writes `router_sent.json` beside it, so running it again sends nothing twice. It changes
nothing else in `<data>`. The videos and take files follow the next time the station runs with `--router` and no
controller is busy.

After a result, the station uploads the two videos, the original recording and the take (not logs, GEM-X's intermediate
features, or the run folders in sonic-workspace). Uploads pause while a controller is busy. `router_files.json` marks an
evaluation as uploaded. The router stores contents by checksum in `blobs/` and the file names in `evaluations/<id>.json`.
Files are read at upload time: do not re-trim or reprocess a take before they have gone.

### GEM-X on a worker (optional)

With `--gemx-remote` (needs `--router`) the station cuts the clip, queues it on the router and waits; a worker runs GEM-X
and the station fetches the output, then builds the preview and G1 clip itself as before. Start the worker in its own
terminal:

```bash
.venv/bin/python -m colosseum_client.g1_capture.gemx_worker --router http://127.0.0.1:8790
```

The take stays "queued" until a worker with enough free GPU memory takes it. There is no fallback to the station's own
GEM-X: without a worker it waits, and if the router stays unreachable for two minutes it fails (press Process again).
Restarting the station abandons its job. The worker does not know whether a robot run is active on the same PC.
