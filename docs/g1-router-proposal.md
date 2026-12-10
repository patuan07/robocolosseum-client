# Proposal for the RoboColosseum Router: how we would like G1 set up on your side

For the Router admins. We run a Unitree G1 station that compares whole-body controllers (policies that track a
reference motion) in blind A/B evaluations. We would like to send these evaluations to the RoboColosseum Router instead
of our own stand-in. This page says what we would like to have on your side, and what we do if you prefer something
else. We will adapt our side after your answer ([how the two differ today](g1-vs-robocolosseum.md)).

Everything here is based on reading the client code and docs. We have not seen the Router's source and have not sent
anything to it. Where we guess how it behaves, we say so.

## What our station is

- A G1 evaluated on a motion: the evaluator picks a recorded reference motion, and two controllers each try to
  reproduce it. The evaluator scores each side blind and gives a preference. The two controllers run **inside our
  station**, not behind a policy server, and they do not take camera images; they track the motion.
- One third-person camera films each rollout.
- Runs are on a real G1, or in a simulator (practice). We would like simulator runs to be marked `test`.

## What we would like on your side

| # | We would like | Why | If not possible, we do this instead |
|---|---|---|---|
| 1 | Robot type `g1`, Open track, camera role `rollout_view` accepted | Our one camera is a third-person view of the whole robot | Use a camera name you choose |
| 2 | Each of our controllers registered as a **policy for `g1` without a policy server** (the station reports that it ran them). Hidden from the evaluator as for other policies | The Router picks the pair and balances it, as it does for everyone | We keep picking pairs ourselves and send the result with the names of the policies as an extra field (you choose whether to keep it) |
| 3 | `POST /api/eval/next` accepts an optional `available_policy_ids` list, and picks the pair only from it | Not every controller can run on every setup (video-driven, PICO-driven, real, simulator) | The station offers none, and the Router picks from all registered `g1` policies; we register only those that run on both inputs |
| 4 | The assignment's runs carry an opaque policy id per side, which the station maps to its controller through a registry file that we keep and share with you | So that we do not need our own extension key `x_g1` | We keep `x_g1`, which is ignored by anything that does not know it |
| 5 | The instruction is free text that the station fills in, from a stored reference motion | It is the only task information the Router has | Same |
| 6 | An optional `metadata` object on `next` and on the result, stored and not shown (reference motion id, take difficulty 1 to 10) | The same instruction on two motions would otherwise look identical | We put the difficulty in the dataset, and nothing else |
| 7 | The standard result: `success`, `partial_success`, preference, feedback. We send **success = completed the motion** and **partial success = how closely it followed**, 0 to 1 | These are our two scores | If success must equal `partial_success == 1.0`, we send only the partial value and set success from it |
| 8 | Simulator runs accepted with `test: true` (excluded from rankings) | Practice and development runs should not count | We send only real-G1 runs |
| 9 | A LeRobot dataset per run, G1 schema agreed with you (see below) | The Router stores a dataset for every run | We do not upload a dataset; we keep it locally until you say otherwise |
| 10 | One client token for the institution, evaluator name as free text, country from the token | | Whatever you issue |

### G1 dataset (our proposal)

Per run, in the LeRobot layout the client already produces:

- `observation.state`: 29 joint positions (and, if you want, velocities and torques), in the order of the G1 29-DoF
  model; `action`: the 29 commanded joint positions. No gripper.
- `observation.images.rollout_view`: the third-person video.
- `fps`: the controller's control rate. Timestamps from the robot's own state, so that video and states can be lined up.
  (We still have to check how well the two clocks line up for old runs, and we have not built the converter.)
- One `episode` per run; `task` is the instruction; success and partial success as in the result.

We would like you to confirm or change the names and units.

## What we send that the standard Router does not have

Today our station also keeps, locally, whether the robot fell, a four-factor comparison (speed, smoothness, safety,
precision) and three separate note boxes. **We will not send them**; the feedback is one string,
`Policy A feedback: …; Policy B feedback: …; Comparison: …`. If you would like any of it as a structured field, say so.

## Data we will and will not send

- We send: the rollout videos of both sides, the dataset, and the result.
- We do **not** send the original recording of the person who made the reference motion. It can show a face. If you
  want the reference at all, we will send only a rendering of the reference motion on the robot model.
- Nothing is sent until we have an agreed token, and until we have agreed what is kept and for how long.

## Questions we need answered

1. Can a station assign a G1 evaluation with the instruction chosen by the station, and a pair of policies picked by the
   Router from a registered list (rows 2 to 4)?
2. Can a policy be registered without a policy server?
3. Do you accept an optional `metadata` object, or only the standard result (row 6)?
4. Is success `partial_success == 1.0` enforced on the Router or only by the client (row 7)?
5. Do simulator runs belong in the same Router as `test` runs, or do you want a separate robot id (row 8)?
6. What is the G1 dataset schema you want (row 9)?
7. How are policies named and shown on `/web/evals`, and may our controllers appear there under their real names once
   the evaluation is finished?
8. Is there a rate or size limit for videos and datasets?

## What we do meanwhile

- Our station can already talk to a stand-in with the same routes and token ([g1-router.md](g1-router.md)), so once
  you have agreed to rows 1 to 8 our remaining changes are small: the address and token, and removing our extra `x_g1`
  key if rows 2 to 4 are accepted.
- We build the G1 dataset converter and the "send only what is safe" file list after you confirm row 9 and the data
  section.
