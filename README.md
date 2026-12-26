# gform-filler — semantic multi-field Google Form filler

Fast automatic Google Form filler: 1 GET + 1 POST, no browser, stdlib only.
Inspect counts fields in form order with kind, label, required and semantic
class (username/goka, phone, twitter_link, twitter_handle, telegram, email,
screenshot/file, generic_text, choice). Ambiguous or unmapped-required
mappings abort with the ordered field list — never guessed.

## Usage

```bash
cd ~/workspace/gform-filler
./gform_filler.py <form_url> <value>              # fill + submit
./gform_filler.py <form_url> Chuzi --dry-run      # detect only, send nothing
./gform_filler.py <form_url> 08154378896 --label-contains number
./gform_filler.py <form_url> Chuzi --reset-dedup  # clear dedup (manual check first)
```

Exit codes: `0` submitted/dry-run ok · `1` aborted/failed · `2` dedup.

Two authorised entries = two runs, one value each:

```bash
./gform_filler.py <url> Chuzi
./gform_filler.py <url> Sl1cedbread
```

## Hard aborts (never guesses)

- Login-gated, closed, or captcha/bot-check page
- Zero fields, or **more than one** fillable field (multi-field mismatch)
- Single field is radio/checkbox/select/file/password, not text
- Field label matches password/otp/pin/cvv/card/bank/deposit/payment/etc.
- `--label-contains` given and the label doesn't contain it
- Empty value

Receipt is confirmed from the response page ("recorded/thank/submitted").
HTTP 200 with no confirmation = outcome unknown, reported as failed.

## Dedup

`state/submitted.json`, keyed by sha256(form_id + value), file-locked so
parallel watcher spawns can't race. Same form + same value never submits
twice — including after an unknown-outcome submit. Aborts before sending
release the claim, so a retry is allowed. Clear a stuck record only with
`--reset-dedup` after checking by hand.

Log: `state/fill_log.jsonl` (form, field label, outcome — values never logged).

## Watcher hook

```python
from hook import on_form_url
on_form_url(url, "Chuzi")             # detached, watcher never blocks
on_form_url(url, "Chuzi", wait=True)  # inline -> (code, outcome, detail)
```

Or pipe JSON lines from any watcher:

```bash
echo '{"url": "https://forms.gle/...", "values": ["Chuzi", "Sl1cedbread"]}' | ./hook.py
```

## Tests

```bash
python3 tests/test_filler.py   # local dummy forms only, 10 checks
```

Covers dry-run, confirmed submit, dedup, separate value = separate entry,
and multi-field/captcha/closed/radio/label-mismatch aborts. Never run
against a live promo form as a test.

Note: the older multi-field/multi-account filler still lives at
`~/workspace/telegram-mint-watcher/form_fill.py`; this one is deliberately
stricter — exactly one field or nothing.

## Landing page (app.py)

Password-protected web UI: paste Google Form link + comma-separated
entries (comma = end of old entry, beginning of new; auto trim/dedupe,
live preview count). **Dry run** detects only; **Fill & submit** asks
confirm, then submits each entry once via the filler above and shows
per-entry result. Max 2 entries (Chuzi + Sl1cedbread). Only Google Forms hosts accepted.

```bash
LANDING_PASSWORD=<choose-one> PORT=8080 python3 app.py
# http://127.0.0.1:8080  (health: /healthz)
python3 tests/test_app.py   # dry-run only, fill() mocked
```

### Host on Altare (free slot)
App Hosting deploys from a GitHub repo (Procfile + requirements.txt
included, listens on $PORT/0.0.0.0): push this folder to a repo →
console.altare.gg Apps → New app → GitHub repository → set env
`LANDING_PASSWORD` → deploy. Address: `<name>.go.altare.global`.
Note: this uses the 1 free app slot (tracker would need it back).
Dockerfile also included for Docker Apps / any registry.

### Quick public URL without using the slot (tunnel)
```bash
./bin/altr login --no-browser   # approve link in signed-in console
./bin/altr tunnel 8080          # public https URL, app password still on
```
Tunnel lives while the local server + tunnel process run.


## Modes (26 Dec 2026)

- **Builder template (landing):** Inspect form → field list in order →
  one template row per field to fill (Add template field for more), each
  mapped to a detected field + source: `primary`, `twitter`,
  `screenshot`, `fixed`, `skip`. Live mapping preview; dry-run shows the
  exact server mapping in form order before anything is sent.
- **Twitter link mode:** second comma-separated batch, paired by order
  with entries (max 2). Count mismatch or non-x.com/twitter.com link
  aborts. Username field still filled. CLI: `--twitter https://x.com/...`
  or `--twitter @handle`.
- **Screenshot mode:** pick one image per entry in the landing UI, paired
  by order, mapped to the file-upload field in the template.
  **Verdict: not reliably automatable.** Google requires respondents to
  sign into a Google Account for file-upload questions (no setting turns
  it off; files land in the form owner's Drive) and the upload runs
  through Google's signed-in Drive picker with internal tokens — there
  is no documented `formResponse` file POST. The filler detects/maps the
  field, dry-runs the mapping, then aborts clearly on submit instead of
  faking success or sending a partial entry.
- **Linking Google on the site:** sign into Google in your own browser
  (never type password/OTP into the landing page); if Google shows a
  number-matching prompt, tap the same number on your phone; export
  google.com cookies with a cookie-editor extension; paste into the
  landing page in chunks (Add chunk appends, memory only, cleared on
  restart). That linked session covers sign-in-gated text forms;
  screenshot upload still has to happen in that signed-in browser.
- Multi-field submit is one POST, fields in form order, dedup per
  form + primary value. Blocked labels (password/otp/card/bank/etc.)
  still abort; screenshot/proof labels are allowed only when screenshot
  source is explicitly mapped.

## Loop architecture (26 Dec 2026, replaces paired batches)

Template is a loop. Start with one text field; **+ Add text field** adds
another batch field, **+ Add image field** adds the single shared image
(outside the loop, one image for all entries). Each text field holds a
comma-separated batch. Iterations = longest batch; shorter batches cycle:
1 link + 2 usernames submits twice reusing the link, 2 links + 1 username
submits twice reusing the username. Dry-run previews every iteration's
exact mapping in form order. Loop cap is 100 submissions (Chuzi raised it 26 Dec 2026):
batches implying >100 abort, nothing sent.
Inspect is an optional override, not required: unmapped template fields
auto-map to form fields **by order** when counts and kinds match
(text→text, image→file), with semantics validating the pairing (e.g. a
batch of twitter/x links landing on a username field while a twitter
field exists elsewhere aborts). Preview/dry-run show the auto mapping
(`#1 Name (auto by order) <- ...`). Count or kind mismatch aborts once
with a single clear error and the ordered field list; nothing is sent.
Image submit still honest-aborts (Google Drive picker).

Regression fixed same day: (1) literal newline inside a JS string broke
every landing button; (2) FB_PUBLIC_LOAD_DATA_ field fallback had been
dropped, so modern JS-rendered Google Forms parsed as zero fields.
