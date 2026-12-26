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

from gform_filler import (fill, fill_multi, inspect_form, validate_twitter,
                         set_cookie, cookie_diagnostic, set_proxy)
_COOKIE_CHUNKS=[]

PASSWORD = os.environ.get("LANDING_PASSWORD", "")
SECRET = os.environ.get("SESSION_SECRET") or (
    hashlib.sha256(("gform-landing:" + PASSWORD).encode()).hexdigest()
    if PASSWORD else "dev-only-no-password")
MAX_ENTRIES = 82  # Chuzi + Sl1cedbread only (standing boundary)
ALLOWED_HOSTS = {"docs.google.com", "forms.gle", "forms.google.com",
                 "drive.google.com"}

PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Form Filler</title><style>
body{font-family:system-ui,sans-serif;max-width:720px;margin:2rem auto;padding:0 1rem;background:#111;color:#eee}
label{display:block;margin:1rem 0 .3rem;font-weight:600}
input,textarea,select{width:100%;box-sizing:border-box;padding:.7rem;border-radius:8px;border:1px solid #444;background:#1c1c1c;color:#eee;font-size:1rem}
button{padding:.8rem 1.2rem;border:0;border-radius:8px;font-size:1rem;font-weight:700;cursor:pointer;margin:1rem .5rem 0 0}
#dry{background:#333;color:#eee}#go{background:#2e7d32;color:#fff}#inspect{background:#1565c0;color:#fff}
button:disabled{opacity:.5}#preview,#mapping{color:#9c9;font-size:.9rem;margin-top:.4rem;word-break:break-word;white-space:pre-wrap}
li{margin:.3rem 0;word-break:break-word}.ok{color:#7e7}.bad{color:#f88}.dup{color:#fc6}
.row{display:grid;grid-template-columns:2fr 1fr 1fr auto;gap:.4rem;margin:.4rem 0}
small{color:#aaa}
</style></head><body><h1>Form Filler</h1>
<p>Inspect the form first: fields are counted in order with type + meaning.
Then build a template: map each form field to a value source. Nothing is guessed.</p>
<label>Google Form link</label>
<input id="url" type="url" placeholder="https://docs.google.com/forms/d/e/.../viewform" autocomplete="off">
<button id="inspect">Inspect form</button>
<div id="fields"></div>
<h2>Builder template</h2>
<p><small>One row per field you want filled, in form order. Sources: primary entry,
twitter link (paired by order), screenshot (paired by order), fixed text, skip.
Add rows as needed; duplicate/required-unmapped aborts before sending.</small></p>
<div id="rows"></div>
<button id="addrow">+ Add template field</button>
<div id="mapping"></div>
<label>Entries (comma = new entry, max 2)</label>
<textarea id="entries" rows="2" placeholder="Chuzi, Sl1cedbread"></textarea>
<div id="preview"></div>
<label>Twitter/X links (comma-separated, paired by order with entries)</label>
<textarea id="twitter" rows="2" placeholder="https://x.com/a, https://x.com/b"></textarea>
<label>Screenshot for entry 1</label><input id="shot1" type="file" accept="image/*">
<label>Screenshot for entry 2</label><input id="shot2" type="file" accept="image/*">
<p><small>Screenshot/file-upload forms: Google forces respondent sign-in, files go to
form owner's Drive, upload runs in Google's signed-in picker. This site cannot fake
that POST; it will show the mapping and abort clearly instead of partial submit.</small></p>
<button id="dry">Dry run (send nothing)</button>
<button id="go">Fill &amp; submit</button>
<ul id="results"></ul>
<hr><h2>Link Google account (sign-in / screenshot forms)</h2>
<p><small>1. Sign into Google in your own browser (never type password/OTP here).
2. If Google shows a number-matching prompt, tap the same number on your phone.
3. Export cookies for google.com with a cookie-editor extension.
4. Paste below in pieces if copy cuts off; each Add appends. Memory only, cleared on restart.</small></p>
<textarea id="cookie" rows="4" placeholder="Paste cookie chunk"></textarea>
<button id="addcookie">Add chunk</button><button id="clearcookie">Clear cookie</button>
<div id="cookiestatus"></div>
<label>Proxy (your own laptop/phone only, http://host:port)</label>
<input id="proxy" placeholder="http://100.x.x.x:8888">
<button id="setproxy">Set proxy</button><div id="proxystatus"></div>
<script>
const $=id=>document.getElementById(id);let FIELDS=[];
function parseEntries(s){const seen=new Set(),out=[];
 for(const p of s.split(',')){const v=p.trim();
  if(v&&!seen.has(v)){seen.add(v);out.push(v);}}return out;}
function preview(){const e=parseEntries($('entries').value);
 $('preview').textContent=e.length?e.length+' entr'+(e.length==1?'y':'ies')+': '+e.join(' | '):'';showMapping();}
$('entries').addEventListener('input',preview);
$('twitter').addEventListener('input',showMapping);
function defaultSource(f){return f.semantic=='screenshot'?'screenshot':
 (f.semantic=='twitter_link'||f.semantic=='twitter_handle')?'twitter':
 f.kind=='text'?'primary':'skip';}
function addRow(f){const d=document.createElement('div');d.className='row';
 const sel=document.createElement('select');sel.className='fsel';
 FIELDS.forEach(x=>{const o=document.createElement('option');o.value=x.entry;
  o.textContent='#'+(x.index+1)+' '+x.label+' ['+x.kind+'/'+x.semantic+(x.required?', required':'')+']';
  sel.appendChild(o);});
 if(f)sel.value=f.entry;
 const src=document.createElement('select');src.className='ssrc';
 ['primary','twitter','screenshot','fixed','skip'].forEach(v=>{
  const o=document.createElement('option');o.value=v;o.textContent=v;src.appendChild(o);});
 src.value=f?defaultSource(f):'primary';
 const fx=document.createElement('input');fx.className='ffixed';fx.placeholder='fixed text';
 const del=document.createElement('button');del.textContent='x';
 del.onclick=()=>{d.remove();showMapping();};
 [sel,src,fx].forEach(el=>el.addEventListener('change',showMapping));
 d.append(sel,src,fx,del);$('rows').appendChild(d);showMapping();}
$('addrow').onclick=()=>addRow(null);
function template(){return [...document.querySelectorAll('#rows .row')].map(d=>({
 entry:d.querySelector('.fsel').value,source:d.querySelector('.ssrc').value,
 fixed:d.querySelector('.ffixed').value}));}
function showMapping(){const e=parseEntries($('entries').value),t=parseEntries($('twitter').value);
 const lines=template().filter(r=>r.source!='skip').map(r=>{
  const f=FIELDS.find(x=>String(x.entry)==String(r.entry));
  const val=r.source=='primary'?(e[0]||'?'):r.source=='twitter'?(t[0]||'?'):
   r.source=='screenshot'?'screenshot file':r.fixed;
  return '#'+((f?f.index:0)+1)+' '+(f?f.label:r.entry)+' <- '+r.source+': '+val;});
 $('mapping').textContent=lines.length?'Mapping (entry 1 preview):\n'+lines.join('\n'):'';}
$('inspect').onclick=async()=>{const url=$('url').value.trim();
 $('fields').textContent='Inspecting…';
 const r=await fetch('/api/inspect',{method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify({url})});const d=await r.json();
 if(d.error){$('fields').textContent=d.error;return;}
 FIELDS=d.fields;$('rows').innerHTML='';
 $('fields').innerHTML='<b>'+FIELDS.length+' field(s), in order:</b><br>'+FIELDS.map(f=>
  '#'+(f.index+1)+' '+f.label+' ['+f.kind+'/'+f.semantic+(f.required?', required':'')+']').join('<br>');
 FIELDS.forEach(addRow);};
function shotMeta(id){const f=$(id).files[0];
 return f?{name:f.name,type:f.type,size:f.size}:null;}
async function run(dry){
 const url=$('url').value.trim(),entries=parseEntries($('entries').value);
 const ul=$('results');ul.innerHTML='';
 if(!url||!entries.length){ul.innerHTML='<li class="bad">Need a form link and at least one entry.</li>';return;}
 if(!dry&&!confirm('Submit '+entries.length+' entr'+(entries.length==1?'y':'ies')+' to this form?'))return;
 $('dry').disabled=$('go').disabled=true;
 ul.innerHTML='<li>'+(dry?'Dry-running':'Submitting')+' '+entries.length+'…</li>';
 const shots=[shotMeta('shot1'),shotMeta('shot2')].slice(0,entries.length);
 try{
  const r=await fetch('/api/fill',{method:'POST',headers:{'Content-Type':'application/json'},
   body:JSON.stringify({url,entries:$('entries').value,twitter_links:$('twitter').value,
    screenshots:shots.some(Boolean)?shots:[],template:FIELDS.length?template():null,dry_run:dry})});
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
</script></body></html>
"""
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
        body = self.rfile.read(min(length, 12582912)) if length else b""  # screenshots b64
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
        if path == "/api/inspect":
            if not self.authed():
                return self.send_json({"error": "login required"}, 401)
            try:
                req = json.loads(body or b"{}")
            except Exception:
                return self.send_json({"error": "bad JSON"}, 400)
            url = str(req.get("url") or "").strip()
            if not valid_form_url(url):
                return self.send_json(
                    {"error": "link must be a Google Forms https link"}, 400)
            try:
                fields, abort = inspect_form(url)
            except Exception as e:  # noqa: BLE001
                return self.send_json({"error": str(e)}, 200)
            if abort:
                return self.send_json({"error": abort, "fields": []}, 200)
            return self.send_json({"fields": [
                {"index": f["index"], "entry": f["entry"],
                 "label": f["label"], "kind": f["kind"],
                 "semantic": f["semantic"],
                 "required": bool(f.get("required"))} for f in fields]})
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
            # Twitter batch: comma-separated, paired by order.
            twitter_raw = req.get("twitter_links")
            twitters = ([str(x).strip() for x in twitter_raw]
                        if isinstance(twitter_raw, list)
                        else parse_entries(twitter_raw))
            twitters = [t for t in twitters if t]
            if twitters and len(twitters) != len(entries):
                return self.send_json({"error":
                    "twitter links (%d) must match entries (%d), paired "
                    "by order" % (len(twitters), len(entries))}, 400)
            for t in twitters:
                if not validate_twitter(t):
                    return self.send_json(
                        {"error": "invalid twitter/x link or handle: " + t}, 400)
            # Screenshots: [{name,type,size}] paired by order (metadata
            # only server-side; bytes are never submitted - see filler).
            shots = req.get("screenshots") or []
            if not isinstance(shots, list):
                return self.send_json({"error": "screenshots must be a list"}, 400)
            shots = [x for x in shots if x]
            if shots and len(shots) != len(entries):
                return self.send_json({"error":
                    "screenshots (%d) must match entries (%d), paired "
                    "by order" % (len(shots), len(entries))}, 400)
            for x in shots:
                if not isinstance(x, dict) or not str(x.get("name") or ""):
                    return self.send_json({"error": "bad screenshot"}, 400)
                if int(x.get("size") or 0) > 5 * 1024 * 1024:
                    return self.send_json(
                        {"error": "screenshot over 5 MB: " + str(x["name"])}, 400)
                if not str(x.get("type") or "").startswith("image/"):
                    return self.send_json(
                        {"error": "screenshot must be an image: "
                                  + str(x["name"])}, 400)
            template = req.get("template") or None
            if template is not None and not isinstance(template, list):
                return self.send_json({"error": "template must be a list"}, 400)
            results = []
            for i, value in enumerate(entries):  # sequential, once each
                code, outcome, detail = fill_multi(
                    url, value,
                    twitter=twitters[i] if twitters else None,
                    screenshot=shots[i] if shots else None,
                    template=template, dry_run=dry)
                results.append({"value": value, "code": code,
                                "outcome": outcome, "detail": detail})
            return self.send_json({"dry_run": dry, "results": results})
        return self.send_json({"error": "not found"}, 404)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    print("gform-filler landing on 0.0.0.0:%d (password %s)"
          % (port, "on" if PASSWORD else "OFF"), flush=True)
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
