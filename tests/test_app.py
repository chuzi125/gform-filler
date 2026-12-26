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
def fake_fill_multi(url, value, twitter=None, screenshot=None,
                    template=None, dry_run=False, **kw):
    calls.append((url, value, dry_run, twitter, screenshot, template))
    return 0, "dry_run" if dry_run else "submitted", "mocked"
app.fill_multi = fake_fill_multi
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
check("landing builder+twitter+screenshot", code == 200 and
      "Builder template" in body and "Twitter/X links" in body and
      "Screenshot for entry 1" in body and "number-matching" in body)

code, body, _ = req("/api/fill", json.dumps({
    "url": "https://docs.google.com/forms/d/e/abc/viewform",
    "entries": " Chuzi, Sl1cedbread,,Chuzi ", "dry_run": True}).encode(),
    cookie=cookie)
d = json.loads(body)
check("dry-run per-entry", code == 200 and len(d["results"]) == 2
      and all(r["outcome"] == "dry_run" for r in d["results"]))
check("dry-run only, deduped", [c[:3] for c in calls] == [
    ("https://docs.google.com/forms/d/e/abc/viewform", "Chuzi", True),
    ("https://docs.google.com/forms/d/e/abc/viewform", "Sl1cedbread", True)])

# inspect endpoint
code, body, _ = req("/api/inspect", json.dumps(
    {"url": "https://docs.google.com/forms/d/e/abc/viewform"}).encode(),
    cookie=cookie)
d = json.loads(body)
check("inspect fields order/semantic", code == 200 and
      [f["semantic"] for f in d["fields"]] == ["username", "twitter_link"])

# twitter pairing + template passthrough
calls.clear()
tmpl = [{"entry": "111", "source": "primary"},
        {"entry": "222", "source": "twitter"}]
code, body, _ = req("/api/fill", json.dumps({
    "url": "https://docs.google.com/forms/d/e/abc/viewform",
    "entries": "Chuzi, Sl1cedbread",
    "twitter_links": "https://x.com/a, https://x.com/b",
    "template": tmpl, "dry_run": True}).encode(), cookie=cookie)
check("twitter paired by order", code == 200 and
      [c[3] for c in calls] == ["https://x.com/a", "https://x.com/b"] and
      all(c[5] == tmpl for c in calls))
code, body, _ = req("/api/fill", json.dumps({
    "url": "https://docs.google.com/forms/d/e/abc/viewform",
    "entries": "Chuzi, Sl1cedbread",
    "twitter_links": "https://x.com/a", "dry_run": True}).encode(),
    cookie=cookie)
check("twitter count mismatch 400", code == 400)
code, body, _ = req("/api/fill", json.dumps({
    "url": "https://docs.google.com/forms/d/e/abc/viewform",
    "entries": "Chuzi, Sl1cedbread",
    "twitter_links": "https://evil.com/a, https://x.com/b",
    "dry_run": True}).encode(), cookie=cookie)
check("twitter invalid 400", code == 400)

# screenshot pairing validation
calls.clear()
code, body, _ = req("/api/fill", json.dumps({
    "url": "https://docs.google.com/forms/d/e/abc/viewform",
    "entries": "Chuzi, Sl1cedbread",
    "screenshots": [{"name": "a.png", "type": "image/png", "size": 10},
                    {"name": "b.png", "type": "image/png", "size": 10}],
    "dry_run": True}).encode(), cookie=cookie)
check("screenshots paired by order", code == 200 and
      [c[4]["name"] for c in calls] == ["a.png", "b.png"])
code, body, _ = req("/api/fill", json.dumps({
    "url": "https://docs.google.com/forms/d/e/abc/viewform",
    "entries": "Chuzi, Sl1cedbread",
    "screenshots": [{"name": "a.png", "type": "image/png", "size": 10}],
    "dry_run": True}).encode(), cookie=cookie)
check("screenshot count mismatch 400", code == 400)

srv.shutdown()
print("FAILURES:", fails or "none")
sys.exit(1 if fails else 0)
