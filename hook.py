#!/usr/bin/env python3
"""Watcher hook: fire the one-field filler the second a form URL drops.

Import from a watcher:
    from hook import on_form_url
    on_form_url(url, "Chuzi")            # detached, never blocks watcher
    on_form_url(url, "Chuzi", wait=True) # inline, returns (code,out,detail)

Or pipe JSON lines from any watcher process:
    echo '{"url": "https://forms.gle/...", "value": "Chuzi"}' | ./hook.py
    echo '{"url": "...", "values": ["Chuzi", "Sl1cedbread"]}' | ./hook.py

Each value is one entry; dedup in gform_filler stops double-submits.
Results append to state/fill_log.jsonl (values never logged).
"""
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from gform_filler import fill  # noqa: E402


def on_form_url(url, value, wait=False, label_contains=None):
    if wait:
        return fill(url, value, label_contains=label_contains)
    logf = open(os.path.join(HERE, "state", "hook_spawn.log"), "a")
    cmd = [sys.executable, os.path.join(HERE, "gform_filler.py"), url, value]
    if label_contains:
        cmd += ["--label-contains", label_contains]
    subprocess.Popen(cmd, stdout=logf, stderr=subprocess.STDOUT,
                     stdin=subprocess.DEVNULL, start_new_session=True,
                     close_fds=True)
    return None


def main():
    os.makedirs(os.path.join(HERE, "state"), exist_ok=True)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
            url = msg["url"]
            values = msg.get("values") or [msg["value"]]
        except Exception as e:  # noqa: BLE001
            print("bad input: %s" % e, file=sys.stderr)
            continue
        for value in values:
            code, outcome, detail = fill(
                url, value, label_contains=msg.get("label_contains"))
            print(json.dumps({"outcome": outcome, "detail": detail,
                              "code": code}), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
