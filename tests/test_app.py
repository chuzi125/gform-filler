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
def fake_fill(url, value, dry_run=False, **kw):
    calls.append((url, value, dry_run))
    return 0, "dry_run" if dry_run else "submitted", "mocked"
app.fill = fake_fill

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
check("landing", code == 200 and "comma = new entry" in body)

code, body, _ = req("/api/fill", json.dumps({
    "url": "https://docs.google.com/forms/d/e/abc/viewform",
    "entries": " Chuzi, Sl1cedbread,,Chuzi ", "dry_run": True}).encode(),
    cookie=cookie)
d = json.loads(body)
check("dry-run per-entry", code == 200 and len(d["results"]) == 2
      and all(r["outcome"] == "dry_run" for r in d["results"]))
check("dry-run only, deduped", calls == [
    ("https://docs.google.com/forms/d/e/abc/viewform", "Chuzi", True),
    ("https://docs.google.com/forms/d/e/abc/viewform", "Sl1cedbread", True)])

srv.shutdown()
print("FAILURES:", fails or "none")
sys.exit(1 if fails else 0)
