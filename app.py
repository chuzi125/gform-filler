#!/usr/bin/env python3
"""Landing page for gform-filler. Stdlib only.

Paste a Google Form link + comma-separated entries; comma ends one entry
and begins the next. Entries are auto-formatted (trim, drop empties,
dedupe preserving order) in the browser preview and again server-side.
Each entry is filled+submitted once via gform_filler.fill (dedup guard
included). Per-entry results are shown.

Env:
  PORT              listen port (default 8080), binds 0.0.0.0
  LANDING_PASSWORD  if set, landing + API require it (cookie session)
  SESSION_SECRET    cookie signing secret (default: derived from password)
  GFORM_FILLER_STATE  dedup/log dir (default ./state; use /data on Altare)
"""
import hashlib
import hmac
import html
import json
import os
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from gform_filler import fill, set_cookie, cookie_diagnostic, set_proxy
_COOKIE_CHUNKS=[]

PASSWORD = os.environ.get("LANDING_PASSWORD", "")
SECRET = os.environ.get("SESSION_SECRET") or (
    hashlib.sha256(("gform-landing:" + PASSWORD).encode()).hexdigest()
    if PASSWORD else "dev-only-no-password")
MAX_ENTRIES = 200  # Chuzi + Sl1cedbread only (standing boundary)
ALLOWED_HOSTS = {"docs.google.com", "forms.gle", "forms.google.com",
                 "drive.google.com"}

PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Form Filler</title><style>
body{font-family:system-ui,sans-serif;max-width:640px;margin:2rem auto;padding:0 1rem;background:#111;color:#eee}
label{display:block;margin:1rem 0 .3rem;font-weight:600}
input,textarea{width:100%;box-sizing:border-box;padding:.7rem;border-radius:8px;border:1px solid #444;background:#1c1c1c;color:#eee;font-size:1rem}
button{padding:.8rem 1.2rem;border:0;border-radius:8px;font-size:1rem;font-weight:700;cursor:pointer;margin:1rem .5rem 0 0}
#dry{background:#333;color:#eee}#go{background:#2e7d32;color:#fff}
button:disabled{opacity:.5}#preview{color:#9c9;font-size:.9rem;margin-top:.4rem;word-break:break-word}
li{margin:.3rem 0;word-break:break-word}.ok{color:#7e7}.bad{color:#f88}.dup{color:#fc6}
</style></head><body><h1>Form Filler</h1>
<p>One-field Google Form. Paste the link, paste entries separated by commas.</p>
<label>Google Form link</label>
<input id="url" type="url" placeholder="https://docs.google.com/forms/d/e/.../viewform" autocomplete="off">
<label>Entries (comma = new entry)</label>
<textarea id="entries" rows="4" placeholder="Chuzi, Sl1cedbread"></textarea>
<div id="preview"></div>
<button id="dry">Dry run (send nothing)</button>
<button id="go">Fill &amp; submit</button>
<ul id="results"></ul>
<hr><h2>Google cookie (sign-in forms)</h2>
<p>Paste in pieces if copy cuts off. Each Add appends. Memory only, cleared on restart.</p>
<textarea id="cookie" rows="4" placeholder="Paste cookie chunk"></textarea>
<button id="addcookie">Add chunk</button><button id="clearcookie">Clear cookie</button>
<div id="cookiestatus"></div>
<label>Proxy (your own laptop/phone only, http://host:port)</label>
<input id="proxy" placeholder="http://100.x.x.x:8888">
<button id="setproxy">Set proxy</button><div id="proxystatus"></div>
<script>
const $=id=>document.getElementById(id);
function parseEntries(s){const seen=new Set(),out=[];
 for(const p of s.split(',')){const v=p.trim();
  if(v&&!seen.has(v)){seen.add(v);out.push(v);}}return out;}
function preview(){const e=parseEntries($('entries').value);
 $('preview').textContent=e.length?e.length+' entr'+(e.length==1?'y':'ies')+': '+e.join(' | '):'';}
$('entries').addEventListener('input',preview);
async function run(dry){
 const url=$('url').value.trim(),entries=parseEntries($('entries').value);
 const ul=$('results');ul.innerHTML='';
 if(!url||!entries.length){ul.innerHTML='<li class="bad">Need a form link and at least one entry.</li>';return;}
 if(!dry&&!confirm('Submit '+entries.length+' entr'+(entries.length==1?'y':'ies')+' to this form?'))return;
 $('dry').disabled=$('go').disabled=true;
 ul.innerHTML='<li>'+(dry?'Dry-running':'Submitting')+' '+entries.length+'…</li>';
 try{
  const r=await fetch('/api/fill',{method:'POST',headers:{'Content-Type':'application/json'},
   body:JSON.stringify({url,entries:$('entries').value,dry_run:dry})});
  const d=await r.json();
  if(!r.ok){ul.innerHTML='<li class="bad">'+(d.error||('HTTP '+r.status))+'</li>';return;}
  ul.innerHTML=d.results.map(x=>{
   const cls=x.outcome=='submitted'||x.outcome=='dry_run'?'ok':x.outcome=='dedup'?'dup':'bad';
   const li=document.createElement('li');li.className=cls;
   li.textContent=x.value+' — '+x.outcome+': '+x.detail;return li.outerHTML;}).join('');
 }catch(e){ul.innerHTML='<li class="bad">Request failed: '+e+'</li>';}
 finally{$('dry').disabled=$('go').disabled=false;}
}
$('dry').onclick=()=>run(true);$('go').onclick=()=>run(false);
async function cookieOp(op){const r=await fetch('/api/cookie',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({op,chunk:$('cookie').value})});const d=await r.json();$('cookiestatus').textContent=d.status||d.error||'';if(op=='add')$('cookie').value='';}
$('addcookie').onclick=()=>cookieOp('add');$('clearcookie').onclick=()=>cookieOp('clear');
$('setproxy').onclick=async()=>{const r=await fetch('/api/proxy',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({proxy:$('proxy').value})});const d=await r.json();$('proxystatus').textContent=d.status||d.error||'';};
</script></body></html>"""

LOGIN = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Form Filler — login</title><style>
body{font-family:system-ui,sans-serif;max-width:400px;margin:4rem auto;padding:0 1rem;background:#111;color:#eee}
input,button{width:100%;box-sizing:border-box;padding:.8rem;border-radius:8px;font-size:1rem;margin-top:.6rem}
input{border:1px solid #444;background:#1c1c1c;color:#eee}
button{border:0;background:#2e7d32;color:#fff;font-weight:700;cursor:pointer}
.err{color:#f88}</style></head><body><h1>Form Filler</h1>
{err}<form method="post" action="/login">
<input type="password" name="password" placeholder="Password" autofocus>
<button>Open</button></form></body></html>"""


def parse_entries(raw):
    """Comma = end of old entry, beginning of new. Trim, drop empties,
    dedupe preserving order."""
    if isinstance(raw, list):
        raw = ",".join(str(x) for x in raw)
    seen, out = set(), []
    for part in str(raw or "").split(","):
        v = part.strip()
        if v and v not in seen:
            seen.add(v)
            out.append(v)
    return out


def valid_form_url(url):
    try:
        p = urllib.parse.urlparse(url)
    except Exception:
        return False
    return p.scheme == "https" and p.hostname in ALLOWED_HOSTS


def session_token():
    return hmac.new(SECRET.encode(), b"gform-landing-v1",
                    hashlib.sha256).hexdigest()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):  # keep values/URLs out of logs
        pass

    def authed(self):
        if not PASSWORD:
            return True
        cookie = self.headers.get("Cookie", "")
        for part in cookie.split(";"):
            k, _, v = part.strip().partition("=")
            if k == "gform_session" and hmac.compare_digest(
                    v, session_token()):
                return True
        return False

    def send_html(self, body, code=200, extra=None):
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, obj, code=200):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path in ("/healthz", "/health"):
            return self.send_json({"ok": True})
        if path == "/":
            if not self.authed():
                return self.send_html(LOGIN.replace("{err}",""))
            return self.send_html(PAGE)
        return self.send_json({"error": "not found"}, 404)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(min(length, 262144)) if length else b""
        if path == "/login":
            form = urllib.parse.parse_qs(body.decode(errors="ignore"))
            pw = (form.get("password") or [""])[0]
            if PASSWORD and hmac.compare_digest(pw, PASSWORD):
                cookie = ("gform_session=%s; HttpOnly; Path=/; "
                          "Max-Age=2592000; SameSite=Lax" % session_token())
                return self.send_html(
                    '<meta http-equiv="refresh" content="0;url=/">',
                    extra={"Set-Cookie": cookie})
            time.sleep(0.5)  # slow guessing
            return self.send_html(
                LOGIN.replace("{err}",'<p class="err">Wrong password.</p>'), 401)
        if path == "/api/cookie":
            if not self.authed():
                return self.send_json({"error": "login required"}, 401)
            try:
                req = json.loads(body or b"{}")
            except Exception:
                return self.send_json({"error": "bad JSON"}, 400)
            op = req.get("op")
            if op == "clear":
                _COOKIE_CHUNKS.clear()
            elif op == "add":
                chunk = str(req.get("chunk") or "")
                if not chunk:
                    return self.send_json({"error": "empty chunk"}, 400)
                if sum(len(c) for c in _COOKIE_CHUNKS) + len(chunk) > 200000:
                    return self.send_json({"error": "cookie too large"}, 400)
                _COOKIE_CHUNKS.append(chunk)
            else:
                return self.send_json({"error": "bad op"}, 400)
            status = set_cookie("".join(_COOKIE_CHUNKS))
            return self.send_json({"chunks": len(_COOKIE_CHUNKS),
                "chars": sum(len(c) for c in _COOKIE_CHUNKS),
                "status": status})
        if path == "/api/proxy":
            if not self.authed():
                return self.send_json({"error": "login required"}, 401)
            try:
                req = json.loads(body or b"{}")
            except Exception:
                return self.send_json({"error": "bad JSON"}, 400)
            proxy = str(req.get("proxy") or "").strip()
            if proxy and not proxy.startswith(("http://", "https://")):
                return self.send_json({"error": "proxy must start http://"}, 400)
            return self.send_json({"status": set_proxy(proxy)})
        if path == "/api/fill":
            if not self.authed():
                return self.send_json({"error": "login required"}, 401)
            try:
                req = json.loads(body or b"{}")
            except Exception:
                return self.send_json({"error": "bad JSON"}, 400)
            url = str(req.get("url") or "").strip()
            entries = parse_entries(req.get("entries"))
            dry = bool(req.get("dry_run"))
            if not valid_form_url(url):
                return self.send_json(
                    {"error": "link must be a Google Forms https link "
                              "(docs.google.com/forms or forms.gle)"}, 400)
            if not entries:
                return self.send_json({"error": "no entries"}, 400)
            if len(entries) > MAX_ENTRIES:
                return self.send_json(
                    {"error": "too many entries (max %d)" % MAX_ENTRIES}, 400)
            results = []
            for value in entries:  # sequential: one entry, once each
                code, outcome, detail = fill(url, value, dry_run=dry)
                results.append({"value": value, "code": code,
                                "outcome": outcome, "detail": detail})
            return self.send_json({"dry_run": dry, "results": results})
        return self.send_json({"error": "not found"}, 404)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    print("gform-filler landing on 0.0.0.0:%d (password %s)"
          % (port, "on" if PASSWORD else "OFF"), flush=True)
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
