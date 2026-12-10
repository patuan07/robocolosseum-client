# Offline evaluation guide (writing the notes at home)

For a person or an agent working **away from the lab**, with only the review folder from the USB stick. No repository,
no station, no Python package and no network are needed.

## What this is

At the lab, robot evaluations were scored blind (A or B better, fell or not, and so on) but the three text boxes were left
empty or partly empty. Those evaluations are "unfinished". The lab exported them into a folder. Your job at home is to
fill in the text boxes for each evaluation and produce a `notes.json` in that folder. Back in the lab the person imports
`notes.json`, and each evaluation whose three boxes are all filled becomes a finished evaluation.

The three boxes per evaluation:

| key in `notes.json` | box in the page | what to write |
| --- | --- | --- |
| `A` | What did A do? | what policy A's robot did in its video |
| `B` | What did B do? | what policy B's robot did in its video |
| `reason` | Why this preference? | why the overall pick (in the scores) was chosen |

**All three must be filled for an evaluation to count.** There is no "nothing to add" option. An evaluation with an empty
box stays unfinished and is simply tried again later.

The policies are anonymous. Which controller is A or B is not in the folder and must never be guessed or looked up.

## What the folder contains

```
notes/                      the folder (any name)
  index.html                the review page (self-contained, no network)
  data.js                   the evaluations: window.BUNDLE = {...}   (read-only; never edit)
  <evaluation id>/a.mp4     video of policy A for that evaluation
  <evaluation id>/b.mp4     video of policy B
  notes.json                appears once notes are written (see below); may already exist
```

That folder is everything. Nothing is needed from the lab PC.

## Using the page

1. Open `index.html` in a browser (double-click, or serve the folder: `python3 -m http.server 8000 --bind 127.0.0.1` in
   it and open `http://127.0.0.1:8000/index.html`). Both work: `data.js` is loaded with a script tag, not `fetch`.
2. Left: the evaluations, with how many of the three boxes are filled (orange dot = incomplete, green = all three).
   Right: both videos (**Play both** starts them together), the scores given in the lab, and the three boxes. Boxes already
   filled in the lab are shown; edit them only if they are wrong. Empty boxes are outlined in orange.
3. Saving the notes:
   - **Choose this folder** (Chrome/Edge; Brave only if the folder-access flag is enabled): pick the same folder once.
     `notes.json` is then written into it as you type (about half a second after the last key).
   - **Download notes.json** (always works): downloads `notes.json`; move it into the folder, replacing the old one.
   - Everything is also kept in the browser's local storage for this folder's export, so closing the tab loses nothing, but
     only `notes.json` in the folder goes back to the lab.
4. Bring the whole folder back (or just `notes.json`, if the lab folder is still there) and give it to the lab person.

Partial work is fine: a half-filled evaluation just stays unfinished. Later notes overwrite earlier ones.

## If you are an agent

- You can see the videos only if you can open them. Do not invent what a robot did. If you cannot watch the videos, say
  so and ask the person to dictate or write the descriptions; you may only tidy their wording.
- To read the scores and existing notes without a browser, parse `data.js`: it is `window.BUNDLE = <JSON>;`.
  Strip the prefix and the trailing `;` and load the rest as JSON.
- Do not edit `data.js`, `index.html` or the videos.
- Write `notes.json` only in the format below. Keep existing text for boxes you are not changing.

### `data.js` (read-only)

```json
{
  "version": 1,
  "id": "20261209-232300",
  "made": 1796829780.0,
  "items": [
    {
      "id": "20261209-100500-bbbb",
      "saved_at": 1796829480.0,
      "place": "sim",
      "take": {"capture_id": "...", "take_id": "...", "label": "wave", "seconds": 4, "difficulty": 3,
               "instruction": "wave the right hand"},
      "sides": {"A": {"success": true, "fell": false, "follow": 80, "video": "20261209-100500-bbbb/a.mp4"},
                "B": {"success": false, "fell": true, "follow": 30, "video": "20261209-100500-bbbb/b.mp4"}},
      "factors": {"speed": "A2", "smoothness": "tie", "safety": "B1", "precision": "none"},
      "preference": "A",
      "notes": {"A": "", "B": "", "reason": ""},
      "missing": ["A", "B", "reason"]
    }
  ]
}
```

`place` is `sim` or `real`. `success` = completed the motion. `fell` = it fell. `follow` = how well it followed the
requested motion, 0 to 100. `video` is `null` when no video was recorded. Factor values: `A2` A better, `A1` A slightly
better, `tie`, `B1` B slightly better, `B2` B better, `none` nothing to compare. `preference` is `A`, `B` or `tie`.

### `notes.json` (what you produce)

```json
{
  "version": 1,
  "bundle": "20261209-232300",
  "saved": "2026-12-09T15:23:18Z",
  "notes": {
    "20261209-100500-bbbb": {"A": "Stood up and walked to the marker.", "B": "Tripped after 2 s and stayed down.",
                             "reason": "A finished the motion; B fell."}
  }
}
```

- `bundle` should equal `id` in `data.js` (informational; the lab matches notes by evaluation id only).
- Keys under `notes` are evaluation ids from `data.js`; unknown ids are reported and ignored.
- Each box is plain text, at most 4000 characters (extra is cut). Empty strings are ignored, never erase anything.
- Include all three keys for every evaluation you worked on. Evaluations not mentioned stay as they are.

Quick check before handing back (Python 3, standard library only; run in the folder):

```bash
python3 - <<'EOF'
import json
b = json.loads(open('data.js').read().split('=', 1)[1].strip().rstrip(';'))
n = json.load(open('notes.json'))
if n['bundle'] != b['id']: print('note: notes.json was written for another export')
for e in b['items']:
    got = {k: (n['notes'].get(e['id'], {}).get(k) or e['notes'][k]).strip() for k in ('A', 'B', 'reason')}
    left = [k for k, v in got.items() if not v]
    print(e['id'], 'complete' if not left else f'still empty: {left}')
EOF
```

## Limits

- Not tested in Brave itself or from a `file://` page; the page was checked over a local web server in a built-in
  browser, and the lab side (export and import) is covered by tests. If "Choose this folder" does nothing, use the
  download button.
- The browser must be able to play the videos (`.mp4`). If they do not play, nothing else is wrong: tell the lab person.
- Exporting again in the lab never overwrites `notes.json`. A new export has a new `id`; notes still import by
  evaluation id, but keep each `notes.json` with the folder it came from to avoid mixing them up.
