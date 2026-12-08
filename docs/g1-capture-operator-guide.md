# Operator guide: recording motions for the G1

You record yourself doing a motion, cut out the good part, check it, and approve it. The station **never moves the
robot**. Starting it is covered in [g1-capture-run.md](g1-capture-run.md).

The four tabs are used left to right: **Preflight → Capture → Review → Library**.

Screenshots use a sample clip with the face blurred. Your campaign, operator and file names will differ.

## Before you record

### Space and camera

- Tripod, camera at hip height. **The camera must not move** at all: processing assumes it is still.
- Tape a box on the floor. Your **whole body, head to feet, with arms raised**, must stay in the picture at every
  point of the motion, including the far edge of the box.
- One person in the picture. Avoid mirrors, posters of people and screens.
- Good light, plain background, clothes that contrast with the background and are not very baggy.
- At least 720p and 25 fps. Portrait and landscape both work.

### How to stand and move

- Face the camera.
- **Stand still for 2 seconds before and after every motion**: feet about shoulder width, arms relaxed.
- Several motions in one video is fine. Return to standing still between them.
- One take is **at most 20 seconds**.
- While replay on the real robot is new, keep it gentle: waves and slow arm movements. No jumps, kicks, spins,
  kneeling, sitting, lying down or walking around.

## 1. Preflight

![Preflight](images/g1-capture/1-preflight-video.png)

1. Type your name in **operator** at the top.
2. Choose **Video (upload or webcam)**.
3. Check that the dots are green. The GPU line may be yellow; processing then waits its turn.
4. Tick the two boxes once the camera is really set up.
5. Press **Start capture**.

## 2. Capture

![Capture](images/g1-capture/2-capture-video.png)

**A phone or camera file (recommended):** *Choose File*, then **Upload**. The page moves to Review.

**The webcam:**

1. **Start camera**, check you fit inside the dashed guide.
2. **Record**, step into your box, do the motions, **Stop**.
3. With a helper at the keyboard, `S` marks the start and `E` the end of each motion; those become takes. Alone,
   skip this and cut in Review.

## 3. Review

![Review](images/g1-capture/3-review-processed.png)

A **take** is one motion cut out of the recording. Wait until the capture says `ready`.

**Make a take**

1. Play or drag on the timeline to where you are standing still just before the motion. Press `I`.
2. Move to where you are standing still again after it. Press `O`.
3. Press `Enter`. For the next one, press `Esc` first.
4. To adjust, drag a take's edge on the timeline.

**Describe it** in the Takes table: label (e.g. `right hand wave`), instruction (one sentence saying what the
robot is asked to do, e.g. `Wave with your right hand.`), category, difficulty 1 (very easy) to 10
(very hard), flight (did both feet
leave the floor?).

**Process it:** press **Process**. A 6 second take took about 2 minutes. Longer if the GPU is busy.

**Check it.** Select the take and press **Play take**. You get three views: your video, the body model laid over you
(*GEM-X overlay*) and the G1 preview (blue you, orange robot).

| Mark **keep** only if all of these hold | Otherwise |
| --- | --- |
| The overlay stays on your body, including hands and feet | **redo** (better light, whole body in frame) |
| The blue figure does what you did | **redo** |
| The orange figure looks like the same motion | **redo** or try a simpler motion |
| The report shows little or no joint-limit time | The robot cannot reach that pose: **redo** |
| The take starts and ends standing still | Drag the edges, then **Reprocess** |

**discard** is for takes you never want. Editing a take after processing marks it *stale*: process it again.

The G1 preview only shows joint angles. It does **not** show whether the robot can keep its balance.

## 4. Library

![Library](images/g1-capture/4-library-approved.png)

Press **Approve kept takes** on your capture. Every `keep` take must be processed. The *approved* column then shows
how many takes and who approved them. This only writes a file for lab staff; nothing is sent to the robot.

## PICO headset instead of video

![PICO preflight](images/g1-capture/5-preflight-pico.png)

(These two pictures replay an old headset recording, so some checks are red.)

1. Preflight: choose **PICO headset**, put on the headset and trackers, open XRoboToolkit on the headset, press
   **Start PICO session**.
2. Do one test take. Wait for all dots to turn green, tick the boxes, **Start capture**.
3. Stand straight on your mark when the countdown reaches *go*: the system calibrates at that moment.

![PICO capture](images/g1-capture/6-capture-pico.png)

| Controller | Does |
| --- | --- |
| hold A 1 s | start a take (3-2-1), or stop and save it |
| hold B 1 s while recording | discard the current take (saved takes are not affected) |
| hold X 1 s | read back the status |

4. Press **End session**. Review and approve as above; takes can only be processed after the session ends.

## Keys in Review

| Key | Does |
| --- | --- |
| `Space` | play / pause |
| `←` `→` | one frame (with `Shift`: one second) |
| `I` `O` | set start / end |
| `Enter` | save the take |
| `Delete` | delete the selected take |
| `L` | loop the take |
| `Esc` | deselect |
