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

from gform_filler import (fill, fill_multi, fill_loop, expand_loop,
                         inspect_form, validate_twitter,
                         set_cookie, cookie_diagnostic, set_proxy)
_COOKIE_CHUNKS=[]

PASSWORD = os.environ.get("LANDING_PASSWORD", "")
SECRET = os.environ.get("SESSION_SECRET") or (
    hashlib.sha256(("gform-landing:" + PASSWORD).encode()).hexdigest()
    if PASSWORD else "dev-only-no-password")
MAX_ENTRIES = 100  # Chuzi raised cap 26 Dec 2026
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
button:disabled{opacity:.5}#preview{color:#9c9;font-size:.9rem;margin-top:.4rem;word-break:break-word;white-space:pre-wrap}
li{margin:.3rem 0;word-break:break-word}.ok{color:#7e7}.bad{color:#f88}.dup{color:#fc6}
.tfield{border:1px solid #444;border-radius:8px;padding:.6rem;margin:.6rem 0}
small{color:#aaa}
</style></head><body><h1>Form Filler</h1>
<p>Loop builder: each text field holds a comma-separated batch. The loop
repeats for the longest batch; shorter batches cycle (1 link x 2 usernames,
or 2 links x 1 username). One shared image field sits outside the loop.
Unmapped template fields auto-map to form fields BY ORDER when counts and
kinds match (text to text, image to file) - Inspect is an optional override.</p>
<label>Google Form link</label>
<input id="url" type="url" placeholder="https://docs.google.com/forms/d/e/.../viewform" autocomplete="off">
<button id="inspect">Inspect form</button>
<div id="fields"></div>
<h2>Template (loop)</h2>
<div id="tfields"></div>
<button id="addtext">+ Add text field</button>
<button id="addimage">+ Add image field (one for all)</button>
<div id="preview"></div>
<p><small>Screenshot/file-upload: Google forces respondent sign-in, upload runs
in Google's signed-in Drive picker. This site shows the mapping and aborts
clearly instead of faking a submit.</small></p>
<button id="dry">Dry run (send nothing)</button>
<button id="go">Fill &amp; submit loop</button>
<ul id="results"></ul>
<hr><h2>Link Google account (sign-in forms)</h2>
<p><small>1. Sign into Google in your own browser (never type password/OTP here).
2. Number-matching prompt: tap same number on your phone.
3. Export google.com cookies via cookie-editor extension.
4. Paste below in pieces; Add appends. Memory only, cleared on restart.</small></p>
<textarea id="cookie" rows="4" placeholder="Paste cookie chunk"></textarea>
<button id="addcookie">Add chunk</button><button id="clearcookie">Clear cookie</button>
<div id="cookiestatus"></div>
<label>Proxy (your own laptop/phone only, http://host:port)</label>
<input id="proxy" placeholder="http://100.x.x.x:8888">
<button id="setproxy">Set proxy</button><div id="proxystatus"></div>
<script>
const $=id=>document.getElementById(id);let FIELDS=[];
function parseBatch(s){return s.split(',').map(v=>v.trim()).filter(Boolean);}
function fieldOptions(sel,prefer){sel.innerHTML='';
 if(!FIELDS.length){const o=document.createElement('option');o.value='';
  o.textContent='(auto-map by order)';sel.appendChild(o);return;}
 const auto=document.createElement('option');auto.value='';
 auto.textContent='(auto-map by order)';sel.appendChild(auto);
 FIELDS.forEach(x=>{const o=document.createElement('option');o.value=x.entry;
  o.textContent='#'+(x.index+1)+' '+x.label+' ['+x.kind+'/'+x.semantic+(x.required?', required':'')+']';
  sel.appendChild(o);});
 sel.value=prefer||'';}
function addText(prefill){const d=document.createElement('div');d.className='tfield';d.dataset.kind='text';
 const sel=document.createElement('select');sel.className='fsel';fieldOptions(sel,prefill);
 const ta=document.createElement('textarea');ta.className='vals';ta.rows=2;
 ta.placeholder='values, comma-separated (e.g. Chuzi, Sl1cedbread)';
 const del=document.createElement('button');del.textContent='Remove field';
 del.onclick=()=>{d.remove();preview();};
 [sel,ta].forEach(el=>el.addEventListener('input',preview));
 d.append(sel,ta,del);$('tfields').appendChild(d);preview();}
function addImage(){if(document.querySelector('.tfield[data-kind="image"]')){alert('One shared image only');return;}
 const d=document.createElement('div');d.className='tfield';d.dataset.kind='image';
 const sel=document.createElement('select');sel.className='fsel';
 const shot=FIELDS.find(f=>f.semantic=='screenshot');
 fieldOptions(sel,shot?shot.entry:null);
 const inp=document.createElement('input');inp.type='file';inp.accept='image/*';inp.className='img';
 const note=document.createElement('small');note.textContent=' One image for all loop entries.';
 const del=document.createElement('button');del.textContent='Remove field';
 del.onclick=()=>{d.remove();preview();};
 [sel,inp].forEach(el=>el.addEventListener('input',preview));
 d.append(sel,inp,note,del);$('tfields').appendChild(d);preview();}
function loopFields(){return [...document.querySelectorAll('#tfields .tfield')].map(d=>{
 const entry=d.querySelector('.fsel').value||null;
 if(d.dataset.kind=='image'){const f=d.querySelector('.img').files[0];
  return {kind:'image',entry:entry,image:f?{name:f.name,type:f.type,size:f.size}:null};}
 return {kind:'text',entry:entry,values:parseBatch(d.querySelector('.vals').value)};});}
function preview(){const lf=loopFields();
 const texts=lf.filter(f=>f.kind=='text');
 const n=Math.max(1,...texts.map(f=>f.values.length));
 const lines=[];
 const taken=new Set(lf.filter(f=>f.entry).map(f=>String(f.entry)));
 const remaining=FIELDS.filter(x=>!taken.has(String(x.entry)));
 const unmapped=lf.filter(f=>!f.entry);
 const autoMap=new Map();
 if(FIELDS.length&&unmapped.length===remaining.length)
  unmapped.forEach((f,j)=>autoMap.set(f,remaining[j]));
 for(let i=0;i<n;i++){lines.push('Loop '+(i+1)+'/'+n+': '+lf.map((f,fi)=>{
  const fld=FIELDS.find(x=>String(x.entry)==String(f.entry))||autoMap.get(f);
  const name=fld?('#'+(fld.index+1)+' '+fld.label+(f.entry?'':' (auto by order)')):
   ('template #'+(fi+1)+' '+f.kind+' (auto by order)');
  const val=f.kind=='image'?(f.image?f.image.name:'(no image)'):
   (f.values.length?f.values[i%f.values.length]:'?');
  return name+' <- '+val;}).join(' | '));}
 $('preview').textContent=lines.join('\\n');}
$('addtext').onclick=()=>addText(null);
$('addimage').onclick=addImage;
$('inspect').onclick=async()=>{const url=$('url').value.trim();
 $('fields').textContent='Inspecting...';
 try{const r=await fetch('/api/inspect',{method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify({url})});const d=await r.json();
  if(d.error){$('fields').textContent=d.error;return;}
  FIELDS=d.fields;
  $('fields').innerHTML='<b>'+FIELDS.length+' field(s), in order:</b><br>'+FIELDS.map(f=>
   '#'+(f.index+1)+' '+f.label+' ['+f.kind+'/'+f.semantic+(f.required?', required':'')+']').join('<br>');
  document.querySelectorAll('#tfields .fsel').forEach(sel=>fieldOptions(sel,sel.value));
  preview();
 }catch(e){$('fields').textContent='Inspect failed: '+e;}};
async function run(dry){const url=$('url').value.trim(),lf=loopFields();
 const ul=$('results');ul.innerHTML='';
 if(!url){ul.innerHTML='<li class="bad">Need a form link.</li>';return;}
 const n=Math.max(1,...lf.filter(f=>f.kind=='text').map(f=>f.values.length));
 if(!dry&&!confirm('Submit loop of '+n+' entr'+(n==1?'y':'ies')+' to this form?'))return;
 $('dry').disabled=$('go').disabled=true;
 ul.innerHTML='<li>'+(dry?'Dry-running':'Submitting')+' loop...</li>';
 try{const r=await fetch('/api/fill',{method:'POST',headers:{'Content-Type':'application/json'},
   body:JSON.stringify({url:url,loop_fields:lf,dry_run:dry})});
  const d=await r.json();
  if(!r.ok){ul.innerHTML='<li class="bad">'+(d.error||('HTTP '+r.status))+'</li>';return;}
  ul.innerHTML=d.results.map(x=>{
   const cls=x.outcome=='submitted'||x.outcome=='dry_run'?'ok':x.outcome=='dedup'?'dup':'bad';
   const li=document.createElement('li');li.className=cls;
   li.textContent=x.value+' - '+x.outcome+': '+x.detail;return li.outerHTML;}).join('');
 }catch(e){ul.innerHTML='<li class="bad">Request failed: '+e+'</li>';}
 finally{$('dry').disabled=$('go').disabled=false;}}
$('dry').onclick=()=>run(true);$('go').onclick=()=>run(false);
async function cookieOp(op){const r=await fetch('/api/cookie',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({op,chunk:$('cookie').value})});const d=await r.json();$('cookiestatus').textContent=d.status||d.error||'';if(op=='add')$('cookie').value='';}
$('addcookie').onclick=()=>cookieOp('add');$('clearcookie').onclick=()=>cookieOp('clear');
$('setproxy').onclick=async()=>{const r=await fetch('/api/proxy',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({proxy:$('proxy').value})});const d=await r.json();$('proxystatus').textContent=d.status||d.error||'';};
addText(null);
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
            dry = bool(req.get("dry_run"))
            if not valid_form_url(url):
                return self.send_json(
                    {"error": "link must be a Google Forms https link "
                              "(docs.google.com/forms or forms.gle)"}, 400)
            loop_fields = req.get("loop_fields")
            if loop_fields is None:
                # Legacy payload -> loop fields (old simple flow).
                entries = parse_entries(req.get("entries"))
                if not entries:
                    return self.send_json({"error": "no entries"}, 400)
                loop_fields = [{"kind": "text", "entry": None,
                                "values": entries}]
                tw = req.get("twitter_links")
                twitters = ([str(x).strip() for x in tw if str(x).strip()]
                            if isinstance(tw, list) else parse_entries(tw))
                if twitters:
                    loop_fields.append({"kind": "text", "entry": None,
                                        "values": twitters, "_twitter": True})
                shots = [x for x in (req.get("screenshots") or []) if x]
                if shots:
                    loop_fields.append({"kind": "image", "entry": None,
                                        "image": shots[0]})
            if not isinstance(loop_fields, list) or not loop_fields:
                return self.send_json({"error": "no template fields"}, 400)
            # validate batches / image, normalise values
            for f in loop_fields:
                if not isinstance(f, dict):
                    return self.send_json({"error": "bad template field"}, 400)
                kind = f.get("kind", "text")
                if kind == "text":
                    vals = f.get("values")
                    if isinstance(vals, str):
                        vals = parse_entries(vals)
                    vals = [str(v).strip() for v in (vals or []) if str(v).strip()]
                    if not vals:
                        return self.send_json(
                            {"error": "a text field has no values"}, 400)
                    f["values"] = vals
                elif kind == "image":
                    img = f.get("image")
                    if img:
                        if int(img.get("size") or 0) > 5 * 1024 * 1024:
                            return self.send_json(
                                {"error": "image over 5 MB"}, 400)
                        if not str(img.get("type") or "").startswith("image/"):
                            return self.send_json(
                                {"error": "image field must be an image"}, 400)
                elif kind != "fixed":
                    return self.send_json({"error": "bad field kind"}, 400)
            iterations, abort = expand_loop([dict(f) for f in loop_fields])
            if abort:
                return self.send_json({"error": abort}, 400)
            results = []
            for code, outcome, detail in fill_loop(url, loop_fields, dry_run=dry):
                results.append({"value": (detail.split(":")[0]
                                if detail.startswith("loop ") else "loop"),
                                "code": code, "outcome": outcome,
                                "detail": detail})
            return self.send_json({"dry_run": dry, "results": results})
        return self.send_json({"error": "not found"}, 404)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    print("gform-filler landing on 0.0.0.0:%d (password %s)"
          % (port, "on" if PASSWORD else "OFF"), flush=True)
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
