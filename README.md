# gform-filler — one entry, one field, submit

Fast automatic Google Form filler: 1 GET + 1 POST, no browser, stdlib only.
Built for single-field promo forms (e.g. GOKA username/number only).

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
