# G1 station vs. the real RoboColosseum: what is assigned and what is sent

A comparison of what our G1 station exchanges with its stand-in router ([g1-router.md](g1-router.md)) and what the
real RoboColosseum client exchanges with the real Router, what was done to close the gap, and what is still open.

Sources: `g1_capture/router_client.py` and `g1_capture/rollout.py` (ours); `evaluation.py`,
[client-reference.md](client-reference.md) and `ROBOCOLOSSEUM_WORKFLOW.md` (real). The real Router's source is not in
this workspace, so "real" means what the real client sends and what its docs say the Router does. What the Router
accepts or validates has not been checked, and nothing here has been sent to it.

## 1. Who decides what at assignment

| | Real RoboColosseum (Open track) | Our stand-in router, own routes (`/g1`, the default) | Real-style mode (`--router-api colosseum`) |
|---|---|---|---|
| **Task** | The evaluator types the instruction. | The operator picks a recorded take (a reference motion). | Same take; its **instruction is what is sent** as the task. |
| **Pair** | The Router picks two models that fit the robot type and cameras. Names are hidden. | The router picks two controllers from those the station offers. | Same, through `POST /api/eval/next`. The station's list travels in our extension `x_g1`; the real Router has its own registry. |
| **Balancing** | The real Router's rule is not documented in the client repo. | By take, then least-used controllers, then rarest pair, within campaign, mode and input. | Same. |
| **What the client sends to ask** | Robot type, track, instruction, scene, evaluator, institution, country, cameras, LLM providers. | Rollout id, campaign, mode, input, operator, take ids, controllers. | Robot `g1`, track `open`, the take's instruction, one constant scene, evaluator, institution, country, cameras `["rollout_view"]`, `test`, `inference_mode: local`, `recording: false`, plus `x_g1`. |
| **Auth** | Client token and an institution header. | None. Loopback only. | Same token and header (`Authorization: Bearer`, `X-Colosseum-Institution`), checked by the stand-in when started with a token. Health needs none. |

The real Router has no take concept: the motion is whatever the evaluator types, and a policy drives the robot from
observations and action chunks. Ours is the other way round: the take is chosen in advance, and the router only
chooses which two controllers attempt it. Real-style mode does not change that; it makes the request look like the
real one, with the take's instruction as the task.

## 2. What is sent when an evaluation is saved

| Data | Real | Ours, own routes | Real-style mode |
|---|---|---|---|
| Per-side outcome | `success`, `partial_success` (0 to 1) | `success` (completed), `follow` 0 to 100, `fell`, `outcome`, `attempts` | `success` = completed; `partial_success` = follow / 100. The rest stays local. |
| Preference | A, B or tie | A, B or tie | same |
| Per-factor comparison | Not sent. | Speed, smoothness, safety, precision | **Not sent** (kept in `result.json`) |
| Free text | One `feedback` string | Three boxes as separate fields | One string: `Policy A feedback: …; Policy B feedback: …; Comparison: …` |
| Task difficulty | Asked per task, goes out with the dataset | 1 to 10 on the take, inside the take files | Read from the take **when the result is sent** and put in `x_g1` (the real result has no place for it; the real one carries it with the dataset, which is not built). A rating changed later applies to evaluations sent after that. |
| Who and where | Evaluator, institution, country, scene | Operator, institution, scene | Evaluator, institution and country as given at start; one constant scene. These are not read from the take or the mode. |
| Run info | Robot type, side, track, test flag | Mode, dry-run flag, versions, interventions, `assigned_by` | Robot `g1`, track `open`, `test` (true for everything except a real G1). Dry runs are not sent. The rest stays local. |
| **Recording** | LeRobot dataset per run: per-camera video and parquet of states and actions. | One MP4 per side; `session.json`; the requested motion | **Not built.** Files still go to the stand-in's `/g1/files` routes (own extension), not to a dataset route. |
| **Reference** | None. | The original recording, `capture.json`, `takes.json`, `approved.json`, `events.jsonl`, the take folder | Same, to the stand-in only. See open problems: the original recording can show faces. |
| Sent as | Result JSON, then dataset upload | Result JSON, then files by checksum | Standard result JSON on `/api/eval/assignments/{id}/result`, then files by checksum |

## 3. What was done in real-style mode

Everything is offline against the stand-in router. Nothing was sent to a real Router, and no real client token exists
here yet.

1. **Stand-in routes** (`router.py`): `GET /api/health`, `POST /api/eval/next`, `GET /api/eval/assignments/{id}`,
   `POST .../result`, `POST .../abort`, `POST /api/eval/reset`, with the same Bearer token and institution header.
   Shapes follow how `evaluation.py` reads the answers. The result is validated like the real shape (A and B outcomes,
   partial success in 0 to 1, preference A, B or tie) and a different second result for the same id is refused (409).
   An open assignment never shows its controllers. The `/g1/...` routes are unchanged.
2. **Station client** (`router_client.py`, `ColosseumLink`; flags `--router-api colosseum`, `--evaluator`,
   `--country`, the token in an environment variable): a station started with the flag speaks the routes above instead
   of `/g1/...`. Files and GEM-X jobs still use our own routes.
3. **Result mapping**: success and partial success per side, the preference, one `feedback` string, difficulty from the
   take at send time. Fell, factors and the separate note boxes are not sent. Results are still sent about 30 s after
   saving, as before. There is no "final" hold: edit a score or rating later and it takes effect on what is sent
   after that; a result already sent is not sent again (the stand-in refuses a changed one).

Tests: `tests/test_router.py` (token, institution, shapes, refusals, a full station run, a take with no instruction, a
station-picked pair, a discard).

## 4. Summary

**Still sent that the real Router has no place for:**

- our extension key `x_g1` (stand-in only: the controllers, the difficulty);
- the reference motion and the full capture, including the original recording, which can show faces (to the stand-in);
- everything local: `fell`, the factor comparison, the separate note boxes.

**The real Router expects what we do not produce:**

- a policy server and its action chunks (our controllers run inside the station and do not use them);
- a LeRobot dataset with joint states and actions per step;
- a registered robot type, with task and policy records on its side;
- a client token and institution that match each other (the stand-in only checks the ones it was started with).

## 5. Proposed fixes

In the order they would be done:

1. **Do not send what shows faces.** Replace "send everything in the take" with an allowlist: rollout videos, the
   rendered reference motion, pose files; never `source.*`, `clip.mp4` or GEM-X overlays made from the video.
   Needed before anything leaves the lab (router step 4 is on hold for this).
2. **Dataset converter.** Add a `g1` branch to `lerobot_export.export_trial` (G1 shapes: 29-DoF `q`, `dq`, `tau`,
   `q_cmd`; no gripper) and a converter from the simulator `sim.npz` and the real run's `rt/lowstate` and `rt/lowcmd`
   recordings, so a run can be registered and uploaded as the real client does. Then the difficulty moves from `x_g1`
   to the dataset metadata.
3. **Instruction on every take.** A take with an empty instruction cannot be sent in real-style mode (it waits). Refuse
   to start an evaluation on such a take, or show it in the take list, rather than finding out at send time.
4. **Registered robot and policies.** If the admins agree, register `g1` as a robot type and each controller as a policy
   without a policy server (or with a thin one that returns the controller's reference). Then `x_g1` can go.
5. **Constant fields as configuration.** The scene string and country are flags or defaults; if the real Router asks
   for a different scene format, they change in one place.
6. **Result edit after sending.** Decide what an edit after sending means: ask the Router to accept a correction, or
   keep it local and say so.

## 6. Open problems

The request to the Router admins, with what we would like set up on their side and what we do if they say no, is
[g1-router-proposal.md](g1-router-proposal.md).

- **Four questions for the Router admins** (none answered):
  - Can a G1 evaluation be assigned with the take as a fixed task, or must the evaluator type an instruction?
  - Can controllers be registered as policies with no policy server behind them?
  - Will the Router accept an extra key, or only the standard result?
  - Can recordings and takes leave the lab?
- **Success means something else.** Open-track success on the real client is `partial_success == 1.0`. Ours is
  "completed the motion" (essential parts present) and `follow` is how closely, among completed ones. A completed
  side with `follow` 80 is sent as success with 0.8, which the real client never produces. The real Router may check.
- **Per-take balancing is lost on the real Router.** It does not know our takes, so balancing by take only works in the
  stand-in.
- **One institution per token.** The institution has to match the token exactly; the string here is whatever is passed
  with `--institution`. Not checked against the real Router.
- **Constant fields.** One scene string and one camera role (`rollout_view`) are sent for every run, whatever the
  mode. The mode only shows in `test`.
- **`test` for simulator runs.** Simulator and mock runs are sent with `test: true` and so are excluded from rankings.
  A simulator run on the real Router has not been agreed with the admins.
- **Old runs.** Results made without `--router` are not sent by the station at all (`import_results` sends them
  through the `/g1` routes only). They would convert to a dataset only if their states were recorded, and the video and
  state clocks have not been checked to line up.
- **Dry runs and held evaluations** are not sent; an evaluation that waits for its text (unfinished) is also still
  `open` at the router, so `/api/eval/reset` would close it (the station never calls reset).
- **Nothing has run against a real Router.** The shapes follow the client code and docs; the dataset, video and
  fine-tuning routes were not built.
