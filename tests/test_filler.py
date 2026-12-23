#!/usr/bin/env python3
"""Local dummy-form tests. Never touches a live form."""
import json
import os
import sys
import tempfile
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["GFORM_FILLER_STATE"] = tempfile.mkdtemp(prefix="gform-test-")
import gform_filler as gf  # noqa: E402

SUBMITS = []
PAGES = {
    "/forms/d/e/ONE/viewform": """<html><body><div>GOKA Username *</div>
      <input type="text" name="entry.111" aria-required="true"></body></html>""",
    "/forms/d/e/MULTI/viewform": """<html><body><div>Username</div>
      <input type="text" name="entry.111"><div>Twitter</div>
      <input type="text" name="entry.222"></body></html>""",
    "/forms/d/e/CAPTCHA/viewform": """<html><body><div>Username</div>
      <input type="text" name="entry.111">
      <div class="g-recaptcha"></div></body></html>""",
    "/forms/d/e/CLOSED/viewform":
      "<html><body>This form is no longer accepting responses</body></html>",
    "/forms/d/e/GATED/viewform": None,
    "/forms/d/e/RADIO/viewform": """<html><body><div>Pick</div>
      <input type="radio" name="entry.111" value="Yes"></body></html>""",
}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/forms/d/e/GATED/viewform":
            self.send_response(401); self.end_headers()
            self.wfile.write(b"You must sign in to access this content")
            return
        body = PAGES.get(self.path)
        if body is None:
            self.send_response(404); self.end_headers(); return
        self.send_response(200)
        self.send_header("Content-Type", "text/html"); self.end_headers()
        self.wfile.write(body.encode())

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        SUBMITS.append((self.path, urllib.parse.parse_qs(
            self.rfile.read(n).decode())))
        self.send_response(200); self.end_headers()
        self.wfile.write(b"Your response has been recorded.")


def main():
    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % srv.server_address[1]
    one = base + "/forms/d/e/ONE/viewform"
    checks = []

    def check(name, cond):
        checks.append((name, bool(cond)))
        print(("PASS" if cond else "FAIL"), name)

    code, out, _ = gf.fill(one, "Chuzi", dry_run=True)
    check("dry-run ok, nothing sent", code == 0 and not SUBMITS)

    code, out, detail = gf.fill(one, "Chuzi")
    check("one-field submit confirmed", code == 0 and out == "submitted")
    check("exactly one POST, right entry+value",
          len(SUBMITS) == 1
          and SUBMITS[0][0].endswith("/formResponse")
          and SUBMITS[0][1].get("entry.111") == ["Chuzi"])

    code, out, _ = gf.fill(one, "Chuzi")
    check("dedup blocks second submit", code == 2 and len(SUBMITS) == 1)

    code, out, _ = gf.fill(one, "Sl1cedbread")
    check("different value = separate entry",
          code == 0 and len(SUBMITS) == 2)

    code, out, detail = gf.fill(base + "/forms/d/e/MULTI/viewform", "Chuzi")
    check("multi-field picks username, submits once",
          code == 0 and out == "submitted")
    for name, path in [("captcha abort", "CAPTCHA"),
                       ("closed abort", "CLOSED"),
                       ("radio abort", "RADIO")]:
        before = len(SUBMITS)
        code, out, detail = gf.fill(
            base + "/forms/d/e/%s/viewform" % path, "Chuzi")
        check(name, code == 1 and out == "aborted"
              and len(SUBMITS) == before)
        print("   ", detail)

    code, out, detail = gf.fill(
        base + "/forms/d/e/GATED/viewform", "Chuzi", dry_run=True)
    check("401 login-gated clear error, nothing sent",
          code == 1 and "login-gated" in detail and len(SUBMITS) == 3)
    print("   ", detail)

    code, out, _ = gf.fill(one, "NewVal", label_contains="twitter")
    check("label mismatch abort", code == 1 and out == "aborted")

    # GOOGLE_COOKIE formats: header string + JSON export array.
    check("cookie header string passes through",
          gf.normalize_cookie("SID=a; HSID=b") == "SID=a; HSID=b")
    check("cookie JSON array converted, foreign domain dropped",
          gf.normalize_cookie(json.dumps([
              {"name": "SID", "value": "a", "domain": ".google.com"},
              {"name": "OSID", "value": "c", "domain": ".docs.google.com"},
              {"name": "X", "value": "y", "domain": ".example.com"},
          ])) == "SID=a; OSID=c")
    check("cookie JSON with newlines no invalid header",
          "\n" not in gf.normalize_cookie(
              '[\n{\n"name": "SID",\n"value": "a"\n}\n]'))
    check("cookie empty/garbage -> empty",
          gf.normalize_cookie("") == ""
          and gf.normalize_cookie("not a cookie") == "")
    check("redact strips cookie from errors",
          "secretval" not in gf._redact(
              "Invalid header value b'[{\"value\": \"secretval\"}]'"))

    check("__Secure cookies kept, google.com.ng kept",
          gf.normalize_cookie(json.dumps([
              {"name": "__Secure-1PSID", "value": "a", "domain": ".google.com"},
              {"name": "__Secure-3PSIDTS", "value": "b", "domain": ".google.com.ng"},
          ])) == "__Secure-1PSID=a; __Secure-3PSIDTS=b")
    check("duplicate name prefers .google.com over www/docs",
          gf.normalize_cookie(json.dumps([
              {"name": "SID", "value": "stale", "domain": "www.google.com"},
              {"name": "SID", "value": "fresh", "domain": ".google.com"},
              {"name": "SID", "value": "docs", "domain": ".docs.google.com"},
          ])) == "SID=fresh")
    diag = gf.cookie_diagnostic(json.dumps([
        {"name": "SID", "value": "SECRETVAL", "domain": ".google.com"},
        {"name": "X", "value": "y", "domain": ".example.com"}]))
    check("diagnostic names only, no values, flags missing core",
          "SID" in diag and "SECRETVAL" not in diag
          and "X(foreign-domain)" in diag
          and "__Secure-1PSID" in diag)
    check("diagnostic core-present says IP-bound/rotated",
          "IP-bound" in gf.cookie_diagnostic("; ".join(
              "%s=v" % c for c in gf.CORE_COOKIES)))

    srv.shutdown()
    failed = [n for n, ok in checks if not ok]
    print("\n%d/%d passed" % (len(checks) - len(failed), len(checks)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
