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
- `--data` is where recordings go. Without it they go to `~/g1_captures`.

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

## If something is wrong

| You see | Do this |
| --- | --- |
| `address already in use` | The station is already running (just open the page), or add `--port 8782` and use that port |
| Header says `server unreachable` | The terminal was closed. Start it again; saved recordings are still there |
| Processing says `waiting for GPU` | Someone else is using the GPU. It starts by itself when 7000 MB are free. Do not stop their process |
| Processing says `failed` | Read `<data>/<capture_id>/takes/<take_id>/gemx.log`, then press Process again |
| Red names with `*` in the header | Code with uncommitted changes. It is recorded with the data; tell whoever maintains the station |

For options and the data layout, see [g1-capture-station.md](g1-capture-station.md).
