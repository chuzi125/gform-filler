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
    "/forms/d/e/TWITTER/viewform": """<html><body>
      <div>Twitter post link *</div><input type="text" name="entry.222" aria-required="true">
      <div>GOKA Username *</div><input type="text" name="entry.111" aria-required="true">
      <div>Telegram username</div><input type="text" name="entry.333"></body></html>""",
    "/forms/d/e/SHOT/viewform": """<html><body>
      <div>GOKA Username *</div><input type="text" name="entry.111" aria-required="true">
      <div>Upload Telegram subscriber screenshot *</div>
      <input type="file" name="entry.444" aria-required="true"></body></html>""",
    "/forms/d/e/MODERN/viewform": """<html><script>var FB_PUBLIC_LOAD_DATA_=[null,[null,[[1,"GOKA Username",null,0,[[111,null,1]]],[2,"Twitter post link",null,0,[[222,null,1]]],[3,"Upload screenshot",null,13,[[444,null,1]]]]]];</script></html>""",
    "/forms/d/e/NAMELINK/viewform": """<html><body>
      <div>Name</div><input type="text" name="entry.692343008">
      <div>Link</div><input type="text" name="entry.1273976158"></body></html>""",
    "/forms/d/e/DUP/viewform": """<html><body>
      <div>Username</div><input type="text" name="entry.111">
      <div>GOKA Username</div><input type="text" name="entry.222"></body></html>""",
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

    # semantics + order preserved (twitter field first on the form)
    fields, abort = gf.inspect_form(base + "/forms/d/e/TWITTER/viewform")
    check("inspect order+semantics", abort is None and
          [f["semantic"] for f in fields] ==
          ["twitter_link", "username", "telegram"] and
          [f["index"] for f in fields] == [0, 1, 2])
    check("classify variants",
          gf.classify_field("Phone number") == "phone" and
          gf.classify_field("Twitter username") == "twitter_handle" and
          gf.classify_field("Email address") == "email" and
          gf.classify_field("Anything else") == "generic_text" and
          gf.classify_field("Screenshot", "file") == "screenshot")
    check("twitter validate",
          gf.validate_twitter("@chuzi") == "https://x.com/chuzi" and
          gf.validate_twitter("https://x.com/a/status/123") and
          gf.validate_twitter("https://evil.com/a") is None)

    before = len(SUBMITS)
    code, out, detail = gf.fill_multi(
        base + "/forms/d/e/TWITTER/viewform", "Chuzi",
        twitter="https://x.com/chuzi/status/1", dry_run=True)
    print("   ",code,out,detail)
    check("twitter dry-run mapping in form order",
          code == 0 and detail.index("Twitter") < detail.index("GOKA")
          and len(SUBMITS) == before)
    code, out, detail = gf.fill_multi(
        base + "/forms/d/e/TWITTER/viewform", "Chuzi",
        twitter="https://x.com/chuzi/status/1")
    posted = SUBMITS[-1][1]
    check("twitter multi submit one POST right fields",
          code == 0 and posted.get("entry.222") ==
          ["https://x.com/chuzi/status/1"] and
          posted.get("entry.111") == ["Chuzi"] and
          "entry.333" not in posted)
    code, out, detail = gf.fill_multi(
        base + "/forms/d/e/TWITTER/viewform", "Other")
    check("required twitter unmapped abort, listing shown",
          code == 1 and "unmapped" in detail and "entry.222" in detail)
    code, out, detail = gf.fill_multi(
        base + "/forms/d/e/DUP/viewform", "Chuzi", dry_run=True)
    check("ambiguous duplicate username abort",
          code == 1 and "ambiguous" in detail)

    # builder template: explicit mapping incl fixed, wrong-source abort
    tmpl = [{"entry": "222", "source": "twitter"},
            {"entry": "111", "source": "primary"},
            {"entry": "333", "source": "fixed", "fixed": "@chuzi_tg"}]
    code, out, detail = gf.fill_multi(
        base + "/forms/d/e/TWITTER/viewform", "Sl1cedbread",
        twitter="@sl1ced", template=tmpl)
    posted = SUBMITS[-1][1]
    check("template submit all mapped",
          code == 0 and posted.get("entry.333") == ["@chuzi_tg"] and
          posted.get("entry.222") == ["https://x.com/sl1ced"])
    code, out, detail = gf.fill_multi(
        base + "/forms/d/e/TWITTER/viewform", "X", twitter="@x",
        template=[{"entry": "999", "source": "primary"}], dry_run=True)
    check("template unknown field abort", code == 1 and "not on this form" in detail)

    # screenshot: dry-run mapping, real submit clear abort, nothing sent
    before = len(SUBMITS)
    shot = {"name": "sub.png", "type": "image/png", "size": 1234}
    code, out, detail = gf.fill_multi(
        base + "/forms/d/e/SHOT/viewform", "Chuzi", screenshot=shot,
        dry_run=True)
    check("screenshot dry-run mapping + sign-in note",
          code == 0 and "sub.png" in detail and "signed into" in detail)
    code, out, detail = gf.fill_multi(
        base + "/forms/d/e/SHOT/viewform", "Chuzi", screenshot=shot)
    check("screenshot submit aborts, no partial POST",
          code == 1 and "file-upload" in detail and len(SUBMITS) == before)

    # --- regression: modern form, fields only in load data ---
    fields, abort = gf.inspect_form(base + "/forms/d/e/MODERN/viewform")
    check("REGRESSION modern load-data fields parsed in order",
          not abort and [f["entry"] for f in fields] == ["111", "222", "444"]
          and fields[2]["kind"] == "file" and fields[0]["required"])

    # --- loop architecture ---
    tw = base + "/forms/d/e/TWITTER/viewform"
    before = len(SUBMITS)
    res = gf.fill_loop(tw, [
        {"kind": "text", "entry": "111", "values": ["LoopA", "LoopB"]},
        {"kind": "text", "entry": "222", "values": ["https://x.com/one"]},
    ])
    check("loop 1 link x 2 usernames reuses link",
          len(res) == 2 and all(r[0] == 0 for r in res)
          and len(SUBMITS) == before + 2
          and SUBMITS[-2][1]["entry.222"] == SUBMITS[-1][1]["entry.222"] == ["https://x.com/one"]
          and SUBMITS[-2][1]["entry.111"] == ["LoopA"]
          and SUBMITS[-1][1]["entry.111"] == ["LoopB"])
    before = len(SUBMITS)
    res = gf.fill_loop(tw, [
        {"kind": "text", "entry": "111", "values": ["Solo"]},
        {"kind": "text", "entry": "222",
         "values": ["https://x.com/a", "https://x.com/b"]},
    ])
    check("loop vice versa 2 links x 1 username",
          len(res) == 2 and len(SUBMITS) == before + 2
          and SUBMITS[-2][1]["entry.111"] == SUBMITS[-1][1]["entry.111"] == ["Solo"]
          and SUBMITS[-1][1]["entry.222"] == ["https://x.com/b"])
    res = gf.fill_loop(tw, [
        {"kind": "text", "entry": "111", "values": ["v%d" % i for i in range(101)]}])
    check("loop >100 cap aborts", res[0][0] == 1 and "cap is 100" in res[0][2])
    # shared image dry-run, out of loop
    shot = base + "/forms/d/e/SHOT/viewform"
    before = len(SUBMITS)
    res = gf.fill_loop(shot, [
        {"kind": "text", "entry": "111", "values": ["ImgA", "ImgB"]},
        {"kind": "image", "entry": "444",
         "image": {"name": "shared.png", "type": "image/png", "size": 10}},
    ], dry_run=True)
    check("shared image dry-run both iterations, nothing sent",
          len(res) == 2 and all("shared.png" in r[2] for r in res)
          and "loop 2/2" in res[1][2] and len(SUBMITS) == before)
    res = gf.fill_loop(shot, [
        {"kind": "text", "entry": "111", "values": ["ImgA"]},
        {"kind": "image", "entry": "444",
         "image": {"name": "s.png", "type": "image/png", "size": 10}}])
    check("shared image submit honest abort, no POST",
          res[0][0] == 1 and "file-upload" in res[0][2]
          and len(SUBMITS) == before)
    # --- REGRESSION 26 Dec: unmapped template auto-maps by order ---
    # Chuzi's form shape: #1 Name, #2 Link; 2 usernames x 1 link,
    # no Inspect mapping (entry None on both template fields).
    nl = base + "/forms/d/e/NAMELINK/viewform"
    before = len(SUBMITS)
    res = gf.fill_loop(nl, [
        {"kind": "text", "entry": None, "values": ["Chuzi", "slicedbread"]},
        {"kind": "text", "entry": None, "values": ["X.com/chuzi"]},
    ], dry_run=True)
    check("auto-map by order dry-run preview Name+Link, nothing sent",
          len(res) == 2 and all(r[0] == 0 for r in res)
          and "#1 Name" in res[0][2] and "#2 Link" in res[0][2]
          and "Chuzi" in res[0][2] and "slicedbread" in res[1][2]
          and res[0][2].count("X.com/chuzi") == 1
          and len(SUBMITS) == before)
    res = gf.fill_loop(nl, [
        {"kind": "text", "entry": None, "values": ["Chuzi", "slicedbread"]},
        {"kind": "text", "entry": None, "values": ["X.com/chuzi"]},
    ])
    check("auto-map by order submits loop reuse to right entries",
          len(res) == 2 and all(r[0] == 0 for r in res)
          and len(SUBMITS) == before + 2
          and SUBMITS[-2][1]["entry.692343008"] == ["Chuzi"]
          and SUBMITS[-1][1]["entry.692343008"] == ["slicedbread"]
          and SUBMITS[-2][1]["entry.1273976158"] == ["X.com/chuzi"]
          and SUBMITS[-1][1]["entry.1273976158"] == ["X.com/chuzi"])
    # count mismatch: one unmapped template field vs two form fields
    before = len(SUBMITS)
    res = gf.fill_loop(nl, [
        {"kind": "text", "entry": None, "values": ["OnlyOne"]}])
    check("auto-map count mismatch single clear abort, no POST",
          len(res) == 1 and res[0][0] == 1
          and res[0][2].count("cannot auto-map") == 1
          and "1 template field(s) vs 2 form field(s)" in res[0][2]
          and len(SUBMITS) == before)
    # kind mismatch: text+text template vs text+file form
    res = gf.fill_loop(shot, [
        {"kind": "text", "entry": None, "values": ["A"]},
        {"kind": "text", "entry": None, "values": ["B"]}])
    check("auto-map kind mismatch abort, no POST",
          len(res) == 1 and res[0][0] == 1
          and "does not match form field #2" in res[0][2]
          and len(SUBMITS) == before)
    # image auto-maps to file field by order (dry-run)
    res = gf.fill_loop(shot, [
        {"kind": "text", "entry": None, "values": ["ImgA", "ImgB"]},
        {"kind": "image", "entry": None,
         "image": {"name": "shared.png", "type": "image/png", "size": 10}},
    ], dry_run=True)
    check("auto-map image->file by order dry-run",
          len(res) == 2 and all(r[0] == 0 for r in res)
          and "shared.png" in res[1][2] and len(SUBMITS) == before)
    # old simple flow via loop, no inspect mapping
    before = len(SUBMITS)
    res = gf.fill_loop(one, [{"kind": "text", "entry": None,
                              "values": ["OldFlow"]}])
    check("old one-field flow via loop", res[0][0] == 0
          and SUBMITS[-1][1]["entry.111"] == ["OldFlow"])


    srv.shutdown()
    failed = [n for n, ok in checks if not ok]
    print("\n%d/%d passed" % (len(checks) - len(failed), len(checks)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
