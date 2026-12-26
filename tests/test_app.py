#!/usr/bin/env python3
"""Landing tests: dry-run only, fill() mocked — nothing is ever sent."""
import json
import os
import sys
import threading
import urllib.request
import urllib.error

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["LANDING_PASSWORD"] = "test-pw"
import app  # noqa: E402
from http.server import ThreadingHTTPServer  # noqa: E402

calls = []
def fake_fill_loop(url, loop_fields, dry_run=False, **kw):
    calls.append((url, loop_fields, dry_run))
    from gform_filler import expand_loop
    its, abort = expand_loop([dict(f) for f in loop_fields])
    if abort:
        return [(1, "aborted", abort)]
    return [(0, "dry_run" if dry_run else "submitted",
             "loop %d/%d mocked" % (i + 1, len(its))) for i in range(len(its))]
app.fill_loop = fake_fill_loop
app.inspect_form = lambda url: ([{"index": 0, "entry": "111",
    "label": "GOKA Username", "kind": "text", "semantic": "username",
    "required": True}, {"index": 1, "entry": "222",
    "label": "Twitter post link", "kind": "text",
    "semantic": "twitter_link", "required": True}], None)

srv = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = "http://127.0.0.1:%d" % port
fails = []

def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        fails.append(name)

def req(path, data=None, cookie=None, raw=False):
    r = urllib.request.Request(base + path, data=data)
    if cookie:
        r.add_header("Cookie", cookie)
    if data and not raw:
        r.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(r) as resp:
            return resp.status, resp.read().decode(), resp.headers
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(), e.headers

# parse_entries: comma ends old / begins new, trim, dedupe, drop empties
check("parse", app.parse_entries(" Chuzi,Sl1cedbread ,, Chuzi , 0815 ")
      == ["Chuzi", "Sl1cedbread", "0815"])
check("url allow", app.valid_form_url(
    "https://docs.google.com/forms/d/e/abc/viewform"))
check("url block ssrf", not app.valid_form_url("https://127.0.0.1/x"))

code, body, _ = req("/healthz")
check("health", code == 200)
code, body, _ = req("/")
check("login gate", code == 200 and "Password" in body)
code, body, _ = req("/api/fill", json.dumps(
    {"url": "https://forms.gle/x", "entries": "a", "dry_run": True}).encode())
check("api unauthed 401", code == 401)

code, body, hdrs = req("/login", b"password=test-pw", raw=True)
cookie = hdrs.get("Set-Cookie", "").split(";")[0]
check("login", code == 200 and cookie.startswith("gform_session="))
code, body, _ = req("/", cookie=cookie)
check("landing loop builder", code == 200 and
      "Template (loop)" in body and "+ Add text field" in body and
      "+ Add image field (one for all)" in body and
      "Number-matching" in body)
check("landing auto-map by order copy",
      "auto-map to form fields BY ORDER" in body
      and "(auto-map by order)" in body)
check("REGRESSION no literal newline in JS string",
      "join('\\n')" in body)

code, body, _ = req("/api/fill", json.dumps({
    "url": "https://docs.google.com/forms/d/e/abc/viewform",
    "entries": " Chuzi, Sl1cedbread,,Chuzi ", "dry_run": True}).encode(),
    cookie=cookie)
d = json.loads(body)
check("dry-run per-entry", code == 200 and len(d["results"]) == 2
      and all(r["outcome"] == "dry_run" for r in d["results"]))
check("legacy entries -> one loop text field", len(calls) == 1 and
      calls[0][1][0]["values"] == ["Chuzi", "Sl1cedbread"]
      and calls[0][2] is True)

# inspect endpoint
code, body, _ = req("/api/inspect", json.dumps(
    {"url": "https://docs.google.com/forms/d/e/abc/viewform"}).encode(),
    cookie=cookie)
d = json.loads(body)
check("inspect fields order/semantic", code == 200 and
      [f["semantic"] for f in d["fields"]] == ["username", "twitter_link"])

# loop payload: 1 link x 2 usernames
calls.clear()
code, body, _ = req("/api/fill", json.dumps({
    "url": "https://docs.google.com/forms/d/e/abc/viewform",
    "loop_fields": [
        {"kind": "text", "entry": "111", "values": ["Chuzi", "Sl1cedbread"]},
        {"kind": "text", "entry": "222", "values": ["https://x.com/one"]}],
    "dry_run": True}).encode(), cookie=cookie)
d = json.loads(body)
check("loop 1 link x 2 usernames = 2 results", code == 200
      and len(d["results"]) == 2)
code, body, _ = req("/api/fill", json.dumps({
    "url": "https://docs.google.com/forms/d/e/abc/viewform",
    "loop_fields": [{"kind": "text", "entry": "111",
                     "values": ["v%d" % i for i in range(101)]}],
    "dry_run": True}).encode(), cookie=cookie)
check("loop >100 cap 400", code == 400 and "cap is 100" in body)
code, body, _ = req("/api/fill", json.dumps({
    "url": "https://docs.google.com/forms/d/e/abc/viewform",
    "loop_fields": [
        {"kind": "text", "entry": "111", "values": ["Chuzi", "Sl1cedbread"]},
        {"kind": "image", "entry": "444",
         "image": {"name": "shared.png", "type": "image/png", "size": 10}}],
    "dry_run": True}).encode(), cookie=cookie)
check("shared image loop accepted", code == 200
      and len(json.loads(body)["results"]) == 2)

srv.shutdown()
print("FAILURES:", fails or "none")
sys.exit(1 if fails else 0)
