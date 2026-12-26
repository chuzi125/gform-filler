#!/usr/bin/env python3
"""One-entry, one-field Google Form filler. Fast: 1 GET + 1 POST, no browser.

Fill exactly one text field with exactly one value and submit. Anything
else is a hard abort, never a guess:

- not a Google Form / login-gated / closed / captcha  -> abort
- zero fields, or more than one fillable field        -> abort
- the single field is radio/checkbox/select/file      -> abort
- field label looks like password/otp/card/bank/pay   -> abort
- same form + same value already submitted            -> dedup, no resubmit

Dedup state: state/submitted.json keyed by sha256(form_id + value).
An in-progress/unknown-outcome record also blocks (never double-submit);
clear it explicitly with --reset-dedup only after checking by hand.

Usage:
  gform_filler.py <form_url> <value> [--dry-run]
  gform_filler.py <form_url> <value> --label-contains username
  gform_filler.py --reset-dedup <form_url> <value>

Exit: 0 submitted/dry-run ok, 1 aborted/failed, 2 dedup (already done).
Stdlib only.
"""
import argparse
import fcntl
import http.cookiejar
import hashlib
import html as html_lib
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = os.environ.get("GFORM_FILLER_STATE", os.path.join(HERE, "state"))
DEDUP_PATH = os.path.join(STATE_DIR, "submitted.json")
LOG_PATH = os.path.join(STATE_DIR, "fill_log.jsonl")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
TIMEOUT = 8
# Optional authenticated Google session, set by the owner in the host
# env (never in code/logs). Needed only for sign-in-restricted forms
# (limit-1-response / verified-email / org-only), which answer
# anonymous fetches with HTTP 401 "You must sign in to access".
# Accepts a Cookie header string ("SID=...; HSID=...") OR the JSON
# array cookie-editor extensions export ([{"name":..,"value":..,
# "domain":..}, ...]) — pasting that JSON raw used to crash the fetch
# with "Invalid header value". Values are never logged or echoed.
_GOOGLE_COOKIE_RAW = os.environ.get("GOOGLE_COOKIE", "")


def _cookie_pair(name, value):
    name = str(name or "").strip()
    value = str(value or "").strip()
    if not name or not value:
        return None
    if any(c in name for c in " \t\r\n;="):
        return None
    if any(c in value for c in "\r\n;"):
        return None
    return "%s=%s" % (name, value)


# Core Google session cookies. __Secure-* names are kept verbatim:
# the parser never strips underscores/hyphens (verified by tests).
CORE_COOKIES = ("SID", "HSID", "SSID", "APISID", "SAPISID",
                "__Secure-1PSID", "__Secure-3PSID", "LSID")
_GOOGLE_DOMAIN = re.compile(r"(^|\.)google\.[a-z]{2,}(\.[a-z]{2})?$")


def _domain_priority(domain):
    """Higher wins when an export repeats a name across domains.
    Sending duplicate names lets Google pick the first (often a
    stale www/docs copy), so dedupe by name, preferring .google.com."""
    d = (domain or "").lower().lstrip(".")
    if d in ("google.com",):
        return 4
    if d in ("accounts.google.com", "docs.google.com"):
        return 3
    if _GOOGLE_DOMAIN.search(d):
        return 2
    return 1  # no domain stated (header string)


def parse_cookies(raw):
    """-> (entries, dropped). entries: [(name, value)] deduped by
    name. dropped: [(name, reason)] — names only, never values."""
    raw = (raw or "").strip()
    entries, dropped, seen = {}, [], {}

    def add(name, value, domain=""):
        name = str(name or "").strip()
        value = str(value or "").strip()
        if not name:
            dropped.append(("(unnamed)", "empty-name")); return
        if not value:
            dropped.append((name, "empty-value")); return
        if any(c in name for c in " \t\r\n;="):
            dropped.append((name, "bad-name")); return
        if any(c in value for c in "\r\n;"):
            dropped.append((name, "bad-value")); return
        d = str(domain or "").lower()
        if d and not _GOOGLE_DOMAIN.search(d.lstrip(".")):
            dropped.append((name, "foreign-domain")); return
        pri = _domain_priority(d)
        if name in entries and seen[name] >= pri:
            dropped.append((name, "duplicate-shadowed")); return
        if name in entries:
            dropped.append((name, "duplicate-shadowed"))
        entries[name] = value
        seen[name] = pri

    if not raw:
        return [], dropped
    # Netscape cookies.txt (Get cookies.txt LOCALLY): tab fields
    # domain, flag, path, secure, expiry, name, value
    netscape = [ln for ln in raw.splitlines()
                if ln.count("\t") >= 6 and not ln.startswith("#")]
    if netscape:
        for ln in netscape:
            f = ln.split("\t")
            if len(f) >= 7:
                add(f[5], f[6], f[0])
        return list(entries.items()), dropped
    if raw[:1] in "[{":
        try:
            data = json.loads(raw)
        except Exception:
            data = None
        if isinstance(data, dict) and isinstance(
                data.get("cookies"), list):
            data = data["cookies"]
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict):
                    add(item.get("name"), item.get("value"),
                        item.get("domain") or "")
            return list(entries.items()), dropped
        if isinstance(data, dict):
            for name, value in data.items():
                add(name, value)
            return list(entries.items()), dropped
        for obj in re.findall(r"\{[^{}]*\}", raw):
            nm = re.search(r'"name"\s*:\s*"([^"]+)"', obj)
            vl = re.search(r'"value"\s*:\s*"([^"]*)"', obj)
            dm = re.search(r'"domain"\s*:\s*"([^"]*)"', obj)
            if nm and vl:
                add(nm.group(1), vl.group(1),
                    dm.group(1) if dm else "")
        return list(entries.items()), dropped
    raw = re.sub(r"(?i)^cookie\s*:\s*", "", raw)
    for chunk in re.split(r"[;\r\n]+", raw):
        chunk = chunk.strip()
        if "=" in chunk:
            name, value = chunk.split("=", 1)
            add(name, value)
    return list(entries.items()), dropped


def normalize_cookie(raw):
    """Header string or JSON cookie export -> Cookie header value."""
    entries, _ = parse_cookies(raw)
    return "; ".join("%s=%s" % kv for kv in entries)


def cookie_diagnostic(raw=None):
    """Names-only diagnostic for the gated error. Never values."""
    entries, dropped = parse_cookies(
        _GOOGLE_COOKIE_RAW if raw is None else raw)
    names = [n for n, _ in entries]
    raw = _GOOGLE_COOKIE_RAW if raw is None else raw
    if not names:
        if not (raw or "").strip():
            return "GOOGLE_COOKIE: env is EMPTY on the host."
        if dropped:
            return ("GOOGLE_COOKIE: all %d cookies dropped: %s."
                    % (len(dropped),
                       ", ".join("%s(%s)" % d for d in dropped)))
        return ("GOOGLE_COOKIE: env set (%d chars, starts %r) but "
                "no name/value pairs parsed — wrong format "
                "(encrypted export?). Paste plain JSON array or "
                "header string." % (len(raw.strip()), raw.strip()[:1]))
    missing = [c for c in CORE_COOKIES if c not in names]
    out = "GOOGLE_COOKIE names sent: %s." % ", ".join(sorted(names))
    if dropped:
        out += " Dropped: %s." % ", ".join(
            "%s(%s)" % d for d in dropped)
    if missing:
        out += (" Missing core/LSID/OSID cookies: %s — export was "
                "incomplete (export on google.com, all cookies)."
                % ", ".join(missing))
    else:
        out += (" Core session cookies present but Google still "
                "returned sign-in: session likely IP-bound to the "
                "exporting browser or rotated after export. "
                "Re-export fresh and paste immediately; avoid using "
                "that Chrome profile afterwards.")
    return out


GOOGLE_COOKIE = normalize_cookie(_GOOGLE_COOKIE_RAW)

def set_cookie(raw):
    """Runtime cookie override (chunked paste via landing). Memory only."""
    global _GOOGLE_COOKIE_RAW, GOOGLE_COOKIE
    _GOOGLE_COOKIE_RAW = raw or ""
    GOOGLE_COOKIE = normalize_cookie(_GOOGLE_COOKIE_RAW)
    return cookie_diagnostic()


def _redact(text):
    """Strip cookie material from error text before it is shown/logged."""
    out = str(text)
    for secret in (_GOOGLE_COOKIE_RAW.strip(), GOOGLE_COOKIE):
        if secret and len(secret) > 8:
            out = out.replace(secret, "[cookie redacted]")
    # urllib echoes the offending header bytes; cut anything after it.
    out = re.sub(r"Invalid header value.*", "invalid cookie header",
                 out, flags=re.S)
    return out
SIGNIN_MARKERS = ("you must sign in to access",
                  "sign in to your google account",
                  "allow google forms access to your necessary cookies")
BROWSER_HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Upgrade-Insecure-Requests": "1",
}

BLOCKED = ["password", "otp", "pin", "cvv", "card", "bank", "deposit",
           "payment", "pay", "amount", "screenshot", "receipt",
           "transaction", "proof"]
CAPTCHA = ["recaptcha", "hcaptcha", "cf-turnstile", "turnstile",
           "unusual traffic", "are you a robot", "verify you are human"]


# ------------------------------------------------------------------ dedup

def form_key(url):
    m = re.search(r"/forms/d/(?:e/)?([\w-]+)", url or "")
    if m:
        return "gform:" + m.group(1)
    return (url or "").split("?")[0].rstrip("/")


def dedup_key(url, value):
    return hashlib.sha256(
        (form_key(url) + "\x00" + value).encode()).hexdigest()


class Dedup:
    """File-locked dedup store; claim() is atomic across processes."""

    def __init__(self, path=DEDUP_PATH):
        self.path = path
        os.makedirs(os.path.dirname(path), exist_ok=True)

    def _load(self):
        try:
            return json.load(open(self.path))
        except Exception:
            return {}

    def _save(self, data):
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, self.path)

    def claim(self, key, url):
        """True if we own the submit; False if already done/in-flight."""
        lock_path = self.path + ".lock"
        with open(lock_path, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = self._load()
            if key in data:
                return False
            data[key] = {"status": "in_progress", "ts": int(time.time()),
                         "form": form_key(url)}
            self._save(data)
            return True

    def finish(self, key, status, detail):
        lock_path = self.path + ".lock"
        with open(lock_path, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = self._load()
            if status == "aborted_pre_submit":
                data.pop(key, None)  # nothing sent; retry allowed
            else:
                data[key] = {"status": status, "ts": int(time.time()),
                             "detail": detail}
            self._save(data)

    def reset(self, key):
        lock_path = self.path + ".lock"
        with open(lock_path, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = self._load()
            existed = data.pop(key, None) is not None
            self._save(data)
            return existed


def log(rec):
    os.makedirs(STATE_DIR, exist_ok=True)
    rec["ts"] = int(time.time())
    with open(LOG_PATH, "a") as f:
        f.write(json.dumps(rec) + "\n")


# ------------------------------------------------------------------ fetch

class _MergingCookieProcessor(urllib.request.HTTPCookieProcessor):
    """Jar cookies (set on redirects) MERGED with GOOGLE_COOKIE.
    Stock add_cookie_header does neither merge direction: with a
    manual Cookie header present it leaves jar cookies unsent, and
    without one the jar alone would replace the auth session after
    the first redirect sets a cookie."""
    def http_request(self, request):
        self.cookiejar.add_cookie_header(request)
        jar_hdr = request.get_header("Cookie") or ""
        have = {c.split("=", 1)[0].strip()
                for c in jar_hdr.split(";") if "=" in c}
        extra = ["%s=%s" % kv for kv in parse_cookies(
            _GOOGLE_COOKIE_RAW)[0] if kv[0] not in have]
        merged = "; ".join([c for c in [jar_hdr] + extra if c])
        if merged:
            request.add_unredirected_header("Cookie", merged)
        return request
    https_request = http_request


PROXY = os.environ.get("GFORM_PROXY", "")
def set_proxy(url):
    global PROXY
    PROXY = (url or "").strip()
    return "proxy set" if PROXY else "proxy cleared (direct)"

def _opener():
    jar = http.cookiejar.CookieJar()
    handlers=[_MergingCookieProcessor(jar)]
    if PROXY:
        handlers.append(urllib.request.ProxyHandler({"http":PROXY,"https":PROXY}))
    return urllib.request.build_opener(*handlers)


def _headers(extra=None):
    h = dict(BROWSER_HEADERS)
    pairs = dict(parse_cookies(_GOOGLE_COOKIE_RAW)[0])
    ts = str(int(time.time()))
    parts = []
    for name, label in (("SAPISID","SAPISIDHASH"),
                        ("__Secure-1PAPISID","SAPISID1PHASH"),
                        ("__Secure-3PAPISID","SAPISID3PHASH")):
        if pairs.get(name):
            digest = hashlib.sha1(
                (ts + " " + pairs[name] + " https://docs.google.com")
                .encode()).hexdigest()
            parts.append("%s %s_%s" % (label, ts, digest))
    if parts:
        h["Authorization"] = " ".join(parts)
        h["x-goog-authuser"] = "0"
    # Cookie header is built by _MergingCookieProcessor per request.
    h.update(extra or {})
    return h


def gated_msg():
    return (
        "login-gated: Google returned its sign-in page on every "
        "variant tried (short/long link, usp stripped, embedded, "
        "authuser=0). Form is public to signed-in Google accounts, "
        "not anonymous visitors (verified-email / limit-1-response "
        "/ organisation-only). " + cookie_diagnostic())


GATED_MSG = gated_msg()

def _variants(url):
    """Fetch variants: as pasted, usp stripped, embedded. Deduped."""
    out = [url]
    p = urllib.parse.urlparse(url)
    if "/viewform" in p.path:
        base = urllib.parse.urlunparse((p.scheme, p.netloc, p.path,
                                        "", "", ""))
        out += [base, base + "?embedded=true",
                base + "?authuser=0"]
    seen, uniq = set(), []
    for u in out:
        if u not in seen:
            seen.add(u); uniq.append(u)
    return uniq


def _fetch_once(url, opener):
    req = urllib.request.Request(url, headers=_headers())
    with opener.open(req, timeout=TIMEOUT) as r:
        return r.geturl(), r.read().decode("utf-8", errors="ignore")


def fetch(url, opener=None):
    """GET with cookie jar (forms.gle -> docs.google.com redirects set
    cookies Google expects back). Tries link variants before calling
    a form login-gated. Returns (final_url, html)."""
    opener = opener or _opener()
    if _GOOGLE_COOKIE_RAW.strip():
        try:  # refresh rotating PSIDTS before it goes stale
            req = urllib.request.Request(
                "https://accounts.google.com/RotateCookies",
                data=b'[0,"-0000000000000000000"]',
                headers=_headers({"Content-Type": "application/json"}),
                method="POST")
            opener.open(req, timeout=TIMEOUT).read()
        except Exception:
            pass
    candidates, tried, last = _variants(url), set(), None
    while candidates:
        cand = candidates.pop(0)
        if cand in tried:
            continue
        tried.add(cand)
        try:
            final, html = _fetch_once(cand, opener)
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="ignore").lower()
            if e.code in (401, 403) or any(m in body
                                           for m in SIGNIN_MARKERS):
                # forms.gle 401 reveals the long URL: try its variants
                for v in _variants(e.geturl()):
                    if v not in tried:
                        candidates.append(v)
                last = RuntimeError(gated_msg())
                continue
            if last is not None and "login-gated" in str(last):
                continue  # variant 404 etc. doesn't undo the gate
            raise RuntimeError("fetch HTTP %s" % e.code)
        except Exception as e:  # noqa: BLE001
            last = RuntimeError("fetch failed: %s" % _redact(e))
            continue
        if "accounts.google.com" in final or any(
                m in html.lower() for m in SIGNIN_MARKERS):
            for v in _variants(cand):
                if v not in tried:
                    candidates.append(v)
            last = RuntimeError(gated_msg())
            continue
        return final, html
    raise last or RuntimeError("fetch failed")


# ------------------------------------------------------------------ parse

def _attrs(tag):
    return {m.group(1).lower(): m.group(2)
            for m in re.finditer(r'([\w-]+)\s*=\s*"([^"]*)"', tag)}


def _label_before(html, pos):
    window = html[max(0, pos - 2500):pos]
    window = re.sub(r"<script.*?</script>", " ", window, flags=re.S | re.I)
    window = re.sub(r"<style.*?</style>", " ", window, flags=re.S | re.I)
    window = re.sub(r"<[^>]+>", "\n", window)
    lines = [ln.strip() for ln in html_lib.unescape(window).split("\n")]
    for line in reversed([ln for ln in lines if ln]):
        if 1 < len(line) <= 120 and line not in ("*", "Required") \
                and not line.startswith("http") \
                and "[null" not in line and "%.@" not in line \
                and not line.startswith("["):
            return line
    return ""


def _load_data_fields(html):
    """[(title, entry, kind, required)] from FB_PUBLIC_LOAD_DATA_ or
    regex fallback. Item shape: [qid, title, desc, type, [[entry,
    options, required], ...], ...]; type 13=file, 2/3/4=choice."""
    out = []
    m = re.search(r"FB_PUBLIC_LOAD_DATA_\s*=\s*(\[.*?)\s*;\s*</script>",
                  html, re.S)
    data = None
    if m:
        try:
            data = json.loads(m.group(1))
        except Exception:
            data = None
    def walk(node):
        if isinstance(node, list):
            if (len(node) >= 5 and isinstance(node[1], str)
                    and isinstance(node[3], int)
                    and isinstance(node[4], list) and node[4]
                    and isinstance(node[4][0], list) and node[4][0]
                    and isinstance(node[4][0][0], int)):
                kind = ("file" if node[3] == 13 else
                        "radio" if node[3] in (2, 3, 4) else "text")
                req = len(node[4][0]) > 2 and bool(node[4][0][2])
                out.append((html_lib.unescape(node[1]),
                            str(node[4][0][0]), kind, req))
                return
            for x in node:
                walk(x)
    if data is not None:
        walk(data)
    if not out:
        for mm in re.finditer(r'"([^"]{2,120})",[^]]*?\[\[(\d{6,}),', html):
            out.append((html_lib.unescape(mm.group(1)), mm.group(2),
                        "text", False))
    seen, uniq = set(), []
    for t in out:
        if t[1] not in seen:
            seen.add(t[1]); uniq.append(t)
    return uniq


def parse_fields(html):
    """All fillable entry.N fields: [{entry, label, kind}]."""
    fields, order = {}, []

    def ensure(entry):
        if entry not in fields:
            fields[entry] = {"entry": entry, "label": "", "kind": "text", "required": False}
            order.append(entry)
        return fields[entry]

    for m in re.finditer(r"<(input|textarea|select)\b[^>]*>", html, flags=re.I):
        attrs = _attrs(m.group(0))
        em = re.match(r"entry\.(\d+)$", attrs.get("name", ""))
        if not em:
            continue
        itype = attrs.get("type", "text").lower()
        if itype in ("hidden", "submit", "button"):
            continue
        f = ensure(em.group(1))
        if " required" in m.group(0) or attrs.get("aria-required") == "true":
            f["required"] = True
        f["kind"] = ("select" if m.group(1).lower() == "select" else
                     itype if itype in ("radio", "checkbox", "file",
                                        "password") else "text")
        if not f["label"]:
            f["label"] = (attrs.get("aria-label", "")
                          or _label_before(html, m.start()))

    if not fields:
        # Modern viewform pages carry fields only in FB_PUBLIC_LOAD_DATA_
        # (JS-rendered, no <input> tags). Dropping this fallback was the
        # 26 Dec "nothing works" regression: real forms parsed as 0 fields.
        for title, entry, kind, req in _load_data_fields(html):
            f = ensure(entry)
            f["label"] = title; f["kind"] = kind; f["required"] = req
    out = [fields[e] for e in order]
    for i, f in enumerate(out):
        f["index"] = i
        f["semantic"] = classify_field(f["label"], f["kind"])
    return out


def check_page(final_url, html):
    """Abort reason for the page itself, or None."""
    low = html.lower()
    if "accounts.google.com" in final_url or \
            "sign in - google accounts" in low or \
            any(m in low for m in SIGNIN_MARKERS):
        return gated_msg()
    if "no longer accepting" in low:
        return "form closed (no longer accepting responses)"
    for marker in CAPTCHA:
        if marker in low:
            return "captcha/bot-check present (%s)" % marker
    return None


# ------------------------------------------------------------- semantics

SEMANTIC_PATTERNS = [
    ("screenshot", r"screenshot|screen ?shot|upload|attach|proof of|subscriber.*(pic|image|photo)"),
    ("twitter_link", r"twitter|x\.com|tweet.*(link|url)|retweet.*(link|url)|post link"),
    ("telegram", r"telegram|tg username"),
    ("email", r"e-?mail"),
    ("phone", r"phone|mobile|whatsapp|number|contact"),
    ("username", r"user ?name|goka|handle|account name|your name|^name$"),
]

def classify_field(label, kind="text"):
    """Semantic class from label+kind. Order matters: screenshot and
    twitter-link labels often also contain username/handle words."""
    low = (label or "").strip().lower()
    if kind == "file":
        return "screenshot"
    if kind in ("radio", "checkbox", "select"):
        return "choice"
    if kind == "password":
        return "blocked"
    for name, pat in SEMANTIC_PATTERNS:
        if re.search(pat, low):
            if name == "twitter_link" and re.search(
                    r"user ?name|handle|@", low) and not re.search(
                    r"link|url|post|tweet|retweet", low):
                return "twitter_handle"
            return name
    return "generic_text"

def field_listing(fields):
    return "; ".join(
        "#%d %s [entry.%s, %s/%s%s]" % (
            f.get("index", i) + 1, f["label"] or "(unlabelled)",
            f["entry"], f["kind"], f.get("semantic") or
            classify_field(f["label"], f["kind"]),
            ", required" if f.get("required") else "")
        for i, f in enumerate(fields))

def inspect_form(url, opener=None):
    """Fetch + parse only. Returns (fields, abort_or_None)."""
    opener = opener or _opener()
    final_url, html = fetch(url, opener=opener)
    abort = check_page(final_url, html)
    if abort:
        return [], abort
    return parse_fields(html), None

def validate_twitter(value):
    """Accept x.com/twitter.com URL or @handle. Return normalised or None."""
    v = (value or "").strip()
    if re.fullmatch(r"@?[A-Za-z0-9_]{1,15}", v):
        return "https://x.com/" + v.lstrip("@")
    m = re.fullmatch(
        r"https?://(www\.)?(twitter\.com|x\.com)/[A-Za-z0-9_]{1,15}"
        r"(/status/\d+)?/?(\?.*)?", v)
    return v if m else None

HARD_BLOCKED = ["password", "otp", "pin", "cvv", "card", "bank",
                "deposit", "payment", "pay", "amount", "receipt",
                "transaction"]
SOURCES = ("primary", "twitter", "screenshot", "fixed", "skip")

def _blocked_label(label, allow_screenshot=False):
    low = (label or "").lower()
    words = HARD_BLOCKED if allow_screenshot else BLOCKED
    return any(re.search(r"\b" + re.escape(b) + r"\b", low)
               for b in words)

def build_mapping(fields, template=None, twitter=None, screenshot=None):
    """Resolve template/auto mapping -> ([{field,source,fixed}], abort).
    Never guesses: duplicate semantics, unmapped required fields, or a
    source/type mismatch abort with the full ordered field list."""
    listing = field_listing(fields)
    if not fields:
        return None, "no fillable field found"
    for f in fields:
        f.setdefault("semantic", classify_field(f["label"], f["kind"]))
    rows = []
    if template:
        seen = set()
        for t in template:
            src = str(t.get("source") or "skip")
            if src not in SOURCES:
                return None, "bad template source %r; fields: %s" % (src, listing)
            if src == "skip":
                continue
            field = None
            if t.get("entry") is not None:
                field = next((f for f in fields
                              if str(f["entry"]) == str(t["entry"])), None)
            elif t.get("index") is not None:
                i = int(t["index"])
                field = fields[i] if 0 <= i < len(fields) else None
            if field is None:
                return None, ("template maps a field not on this form; "
                              "fields in order: %s" % listing)
            if field["entry"] in seen:
                return None, "template maps entry.%s twice; fields: %s" % (
                    field["entry"], listing)
            seen.add(field["entry"])
            rows.append({"field": field, "source": src,
                         "fixed": str(t.get("fixed") or "")})
    else:
        # Auto: one primary (username/phone/email/telegram/generic),
        # twitter only if a link was supplied, screenshot only if a
        # file was supplied. Duplicates of a needed semantic = abort.
        def unique(semantics, source, needed):
            cands = [f for f in fields if f["semantic"] in semantics]
            if len(cands) > 1 and needed:
                return ("ambiguous: %d %s fields, use builder template; "
                        "fields in order: %s" % (len(cands), source, listing))
            if len(cands) == 1 and needed:
                rows.append({"field": cands[0], "source": source, "fixed": ""})
            return None
        err = unique(("twitter_link", "twitter_handle"), "twitter",
                     twitter is not None)
        if err: return None, err
        err = unique(("screenshot",), "screenshot", screenshot is not None)
        if err: return None, err
        # Primary by priority; duplicates at top priority = ambiguous.
        pool = []
        for sem in ("username", "phone", "email", "telegram",
                    "generic_text"):
            pool = [f for f in fields if f["semantic"] == sem
                    and f["kind"] == "text"]
            if pool:
                break
        if len(pool) > 1:
            return None, ("ambiguous: %d possible primary fields, use "
                          "builder template; fields in order: %s"
                          % (len(pool), listing))
        if not pool:
            return None, "no text field for primary entry; fields: %s" % listing
        rows.append({"field": pool[0], "source": "primary", "fixed": ""})
    # Validate every row + required coverage.
    mapped = {r["field"]["entry"] for r in rows}
    for r in rows:
        f, src = r["field"], r["source"]
        if _blocked_label(f["label"], allow_screenshot=(src == "screenshot")):
            return None, "blocked field label: %s" % f["label"]
        if src == "screenshot" and f["kind"] != "file" and f["semantic"] != "screenshot":
            return None, ("screenshot source mapped to non-file field %r; "
                          "fields: %s" % (f["label"], listing))
        if src != "screenshot" and f["kind"] == "file":
            return None, ("file field %r needs screenshot source; fields: %s"
                          % (f["label"], listing))
        if src in ("primary", "twitter") and f["kind"] != "text":
            return None, ("%s source needs a text field, %r is %s; fields: %s"
                          % (src, f["label"], f["kind"], listing))
        if src == "fixed" and not r["fixed"]:
            return None, "fixed source for %r has no value" % f["label"]
        if src == "twitter" and twitter is None:
            return None, "twitter field mapped but no twitter link supplied"
        if src == "screenshot" and screenshot is None:
            return None, "screenshot field mapped but no screenshot supplied"
    missing = [f for f in fields if f.get("required")
               and f["entry"] not in mapped]
    if missing:
        return None, ("required field(s) unmapped: %s; fields in order: %s"
                      % (", ".join(f["label"] or f["entry"] for f in missing),
                         listing))
    rows.sort(key=lambda r: r["field"].get("index", 0))
    return rows, None

def mapping_preview(rows, primary, twitter=None, screenshot=None):
    parts = []
    for r in rows:
        f, src = r["field"], r["source"]
        val = {"primary": primary, "twitter": twitter or "",
               "fixed": r["fixed"],
               "screenshot": (screenshot or {}).get("name", "screenshot")
               if isinstance(screenshot, dict) else str(screenshot or "")}[src]
        parts.append("#%d %s [%s] <- %s: %s" % (
            f.get("index", 0) + 1, f["label"] or f["entry"],
            f["semantic"], src, val))
    return " | ".join(parts)


def pick_field(fields, label_contains=None):
    """The single field, or abort reason. One entry, one field — strict."""
    if not fields:
        return None, "no fillable field found"
    if len(fields) > 1:
        text = [f for f in fields if f["kind"] == "text"]
        named = [f for f in text if re.search(
            r"user ?name|goka|twitter|handle", (f["label"] or ""), re.I)
            and not re.match(r"\s*fill in\b", f["label"] or "", re.I)]
        if len(named) > 1:  # prefer the question, shortest label
            named.sort(key=lambda f: (
                0 if "?" in (f["label"] or "") else 1,
                len(f["label"] or "")))
            named = named[:1]
        listing = "; ".join("%s [%s%s]" % (
            f["label"] or f["entry"], f["kind"],
            ", required" if f.get("required") else "") for f in fields)
        if len(named) != 1:
            return None, ("multi-field form (%d fields: %s) — no single "
                          "username field, abort" % (len(fields), listing))
        others = [f for f in fields if f is not named[0]]
        req = [f for f in others if f.get("required")]
        if req:
            return None, ("username field found (%s) but other required "
                          "fields need values: %s — abort, nothing sent"
                          % (named[0]["label"], listing))
        f = named[0]
        f["others"] = listing
        # fall through to blocked/label checks below
    if len(fields) == 1:
        f = fields[0]
    if f["kind"] != "text":
        return None, "single field is %s, not text — abort" % f["kind"]
    label = (f["label"] or "").lower()
    for b in BLOCKED:
        if re.search(r"\b" + re.escape(b) + r"\b", label):
            return None, "blocked field label: %s" % f["label"]
    if label_contains and label_contains.lower() not in label:
        return None, ("field label %r does not contain %r — abort"
                      % (f["label"], label_contains))
    return f, None


# ----------------------------------------------------------------- submit

def submit(form_url, entry, value, opener=None):
    if "/viewform" in form_url:
        action = form_url.split("/viewform")[0] + "/formResponse"
    elif "/formResponse" in form_url:
        action = form_url.split("?")[0]
    else:
        action = form_url.rstrip("/") + "/formResponse"
    pairs = [("entry.%s" % entry, value), ("fvv", "1"),
             ("draftResponse", "[]"), ("pageHistory", "0"),
             ("fbzx", str(random.randint(10 ** 18, 10 ** 19 - 1))),
             ("submit", "Submit")]
    body = urllib.parse.urlencode(pairs).encode()
    req = urllib.request.Request(action, data=body, headers=_headers({
        "Content-Type": "application/x-www-form-urlencoded",
        "Referer": form_url}))
    try:
        with (opener or _opener()).open(req, timeout=TIMEOUT) as r:
            status, final = r.status, r.geturl()
            text = r.read().decode("utf-8", errors="ignore")
    except urllib.error.HTTPError as e:
        return False, "submit HTTP %s" % e.code, False
    except Exception as e:  # noqa: BLE001
        # Outcome unknown: the entry may have landed. Caller must keep
        # the dedup record so we never submit it twice.
        return False, "submit outcome unknown: %s" % _redact(e), True
    low = text.lower()
    if "accounts.google.com" in final:
        return False, "submit hit Google sign-in", False
    if status == 200 and any(s in low for s in
                             ("recorded", "thank", "submitted",
                              "response has been")):
        return True, "submitted, confirmation seen (HTTP 200)", False
    if status == 200:
        return False, "HTTP 200 but no confirmation seen", True
    return False, "submit HTTP %s" % status, False



def submit_pairs(form_url, pairs, opener=None):
    """One POST, pairs already in form order."""
    if "/viewform" in form_url:
        action = form_url.split("/viewform")[0] + "/formResponse"
    elif "/formResponse" in form_url:
        action = form_url.split("?")[0]
    else:
        action = form_url.rstrip("/") + "/formResponse"
    body_pairs = list(pairs) + [("fvv", "1"), ("draftResponse", "[]"),
        ("pageHistory", "0"),
        ("fbzx", str(random.randint(10 ** 18, 10 ** 19 - 1))),
        ("submit", "Submit")]
    req = urllib.request.Request(
        action, data=urllib.parse.urlencode(body_pairs).encode(),
        headers=_headers({"Content-Type": "application/x-www-form-urlencoded",
                          "Referer": form_url}))
    try:
        with (opener or _opener()).open(req, timeout=TIMEOUT) as r:
            status, final = r.status, r.geturl()
            text = r.read().decode("utf-8", errors="ignore")
    except urllib.error.HTTPError as e:
        return False, "submit HTTP %s" % e.code, False
    except Exception as e:  # noqa: BLE001
        return False, "submit outcome unknown: %s" % _redact(e), True
    low = text.lower()
    if "accounts.google.com" in final:
        return False, "submit hit Google sign-in", False
    if status == 200 and any(x in low for x in
                             ("recorded", "thank", "submitted",
                              "response has been")):
        return True, "submitted, confirmation seen (HTTP 200)", False
    if status == 200:
        return False, "HTTP 200 but no confirmation seen", True
    return False, "submit HTTP %s" % status, False

SCREENSHOT_ABORT = (
    "screenshot mode: form has a file-upload field. Google requires "
    "the respondent to be signed into a Google Account for file-upload "
    "questions (no setting turns this off; files land in the form "
    "owner's Drive). The upload itself runs through Google's signed-in "
    "Drive picker with internal tokens - there is no documented "
    "formResponse file POST, so this filler will not fake it or submit "
    "a partial entry. Link Google on the landing page (paste cookie "
    "chunks from your own signed-in browser; if Google shows a number-"
    "matching prompt, tap the same number on your phone - never give "
    "this site a password/OTP), then submit screenshot forms in that "
    "signed-in browser, or use this filler for the text fields only "
    "if the screenshot field is optional and left unmapped.")

def fill_multi(url, primary, twitter=None, screenshot=None, template=None,
               dry_run=False, label_contains=None, dedup=None):
    """Multi-field fill. screenshot: {name,type,size} metadata (bytes are
    never submitted - see SCREENSHOT_ABORT). Returns (code,outcome,detail)."""
    if not primary or not primary.strip():
        return 1, "aborted", "empty value"
    if twitter is not None:
        twitter = validate_twitter(twitter)
        if not twitter:
            return 1, "aborted", "invalid twitter/x link or handle"
    dedup = dedup or Dedup()
    key = dedup_key(url, primary)
    claimed = False
    if not dry_run:
        if not dedup.claim(key, url):
            log({"form": form_key(url), "outcome": "dedup"})
            return 2, "dedup", "same form + value already submitted"
        claimed = True
    opener = _opener()
    try:
        final_url, html = fetch(url, opener=opener)
    except Exception as e:  # noqa: BLE001
        if claimed:
            dedup.finish(key, "aborted_pre_submit", str(e))
        log({"form": form_key(url), "outcome": "failed", "detail": str(e)})
        return 1, "failed", str(e)
    abort = check_page(final_url, html)
    rows = None
    if not abort:
        fields = parse_fields(html)
        if label_contains:
            rows, abort = build_mapping(fields, template, twitter, screenshot)
            if rows and not any(label_contains.lower() in
                                (r["field"]["label"] or "").lower()
                                for r in rows):
                rows, abort = None, ("no mapped field label contains %r; "
                                     "fields: %s" % (label_contains,
                                                      field_listing(fields)))
        else:
            rows, abort = build_mapping(fields, template, twitter, screenshot)
    if abort:
        if claimed:
            dedup.finish(key, "aborted_pre_submit", abort)
        log({"form": form_key(url), "outcome": "aborted", "detail": abort})
        return 1, "aborted", abort
    preview = mapping_preview(rows, primary, twitter, screenshot)
    if any(r["source"] == "screenshot" for r in rows):
        if dry_run:
            return 0, "dry_run", "mapping: " + preview + " || " + SCREENSHOT_ABORT
        if claimed:
            dedup.finish(key, "aborted_pre_submit", SCREENSHOT_ABORT)
        log({"form": form_key(url), "outcome": "aborted",
             "detail": "screenshot upload not automatable"})
        return 1, "aborted", SCREENSHOT_ABORT + " Mapping was: " + preview
    if dry_run:
        log({"form": form_key(url), "outcome": "dry_run", "detail": preview})
        return 0, "dry_run", "would submit in order: " + preview
    pairs = []
    for r in rows:
        val = {"primary": primary, "twitter": twitter,
               "fixed": r["fixed"]}[r["source"]]
        pairs.append(("entry.%s" % r["field"]["entry"], val))
    ok, detail, unknown = submit_pairs(final_url, pairs, opener=opener)
    dedup.finish(key, "submitted" if ok else
                 ("unknown" if unknown else "aborted_pre_submit"), detail)
    log({"form": form_key(url), "outcome": "submitted" if ok else "failed",
         "detail": preview + " || " + detail})
    return (0, "submitted", detail + " | " + preview) if ok else \
        (1, "failed", detail)


MAX_LOOP = 100  # Chuzi raised cap 26 Dec 2026

def expand_loop(loop_fields):
    """loop_fields: [{entry|index, kind:'text'|'fixed'|'image',
    values:[...], fixed:str, image:{...}}]
    Text fields are looped batches: iterations = max batch length,
    shorter batches cycle (1 link x 2 usernames, and vice versa).
    Image field is OUT of the loop: one shared image for all.
    Returns (iterations, abort); iteration = [{entry,index,kind,value}]"""
    if not loop_fields:
        return None, "no template fields"
    texts = [f for f in loop_fields if f.get("kind", "text") == "text"]
    images = [f for f in loop_fields if f.get("kind") == "image"]
    if len(images) > 1:
        return None, "only one shared image field allowed (one image for all)"
    for f in texts:
        vals = [str(v).strip() for v in (f.get("values") or []) if str(v).strip()]
        if not vals:
            return None, "a text field has no values (comma-separated batch is empty)"
        f["_vals"] = vals
    n = max((len(f["_vals"]) for f in texts), default=1)
    if n > MAX_LOOP:
        return None, ("loop would submit %d entries, cap is %d "
                      "(Chuzi + Sl1cedbread) - abort, nothing sent" % (n, MAX_LOOP))
    iterations = []
    for i in range(n):
        it = []
        for f in loop_fields:
            kind = f.get("kind", "text")
            if kind == "text":
                val = f["_vals"][i % len(f["_vals"])]  # cycle shorter batch
            elif kind == "fixed":
                val = str(f.get("fixed") or "")
                if not val:
                    return None, "fixed field has no value"
            else:  # image, shared, not cycled
                val = f.get("image")
                if not val:
                    return None, "image field added but no image chosen"
            it.append({"entry": f.get("entry"), "index": f.get("index"),
                       "kind": kind, "value": val})
        iterations.append(it)
    return iterations, None

def fill_loop(url, loop_fields, dry_run=False, dedup=None):
    """Submit each loop iteration once. Returns list of
    (code, outcome, detail) per iteration, or [(1,'aborted',why)]."""
    iterations, abort = expand_loop([dict(f) for f in loop_fields])
    if abort:
        return [(1, "aborted", abort)]
    # fetch/parse once, validate mapping once (same every iteration)
    opener = _opener()
    try:
        final_url, html = fetch(url, opener=opener)
    except Exception as e:
        return [(1, "failed", str(e))]
    abort = check_page(final_url, html)
    if abort:
        return [(1, "aborted", abort)]
    fields = parse_fields(html)
    if not fields:
        return [(1, "aborted", "no fillable field found on form")]
    # Resolve template rows to form fields. Explicit entry/index wins
    # (Inspect override). Unmapped rows auto-map BY ORDER to the
    # remaining form fields when counts and kinds match (text->text,
    # image->file); semantics validate the pairing. Count/kind
    # mismatch or a clear semantic conflict aborts once, clearly.
    rows0 = iterations[0]
    explicit, unmapped = {}, []
    for pos, row in enumerate(rows0):
        field = None
        if row["entry"] is not None:
            field = next((f for f in fields if str(f["entry"]) == str(row["entry"])), None)
            if field is None:
                return [(1, "aborted", "template maps entry.%s, which is not "
                         "on this form; fields in order: %s"
                         % (row["entry"], field_listing(fields)))]
        elif row["index"] is not None:
            i = int(row["index"])
            field = fields[i] if 0 <= i < len(fields) else None
            if field is None:
                return [(1, "aborted", "template maps field #%d, which is "
                         "not on this form; fields in order: %s"
                         % (i + 1, field_listing(fields)))]
        if field is None:
            unmapped.append(pos)
        else:
            explicit[pos] = field
    if unmapped:
        taken = {f["entry"] for f in explicit.values()}
        remaining = [f for f in fields if f["entry"] not in taken]
        if len(unmapped) != len(remaining):
            return [(1, "aborted",
                     "cannot auto-map by order: %d template field(s) vs "
                     "%d form field(s) - add/remove template fields to "
                     "match, or Inspect and map manually; fields in "
                     "order: %s" % (len(rows0), len(fields),
                                     field_listing(fields)))]
        for pos, field in zip(unmapped, remaining):
            kind = rows0[pos]["kind"]
            kind_ok = (field["kind"] == "file"
                       or field["semantic"] == "screenshot") \
                if kind == "image" else field["kind"] == "text"
            if not kind_ok:
                return [(1, "aborted",
                         "cannot auto-map by order: template field #%d "
                         "(%s) does not match form field #%d %s (%s) - "
                         "reorder template fields, or Inspect and map "
                         "manually; fields in order: %s"
                         % (pos + 1, kind, field["index"] + 1,
                            field["label"] or field["entry"],
                            field["kind"], field_listing(fields)))]
            # Semantic validation: a batch of twitter/x links landing
            # on a username/phone/email field while a twitter field
            # sits elsewhere means order and meaning disagree.
            vals = loop_fields[pos].get("values")
            vals = vals if isinstance(vals, list) else []
            if kind == "text" and vals and all(
                    validate_twitter(str(v)) and re.search(
                        r"x\.com|twitter\.com|^@", str(v).strip())
                    for v in vals) and field["semantic"] in (
                    "username", "phone", "email", "telegram") and any(
                    f["semantic"] in ("twitter_link", "twitter_handle")
                    for f in fields if f is not field):
                return [(1, "aborted",
                         "cannot auto-map by order: template field #%d "
                         "holds twitter/x links but form field #%d %s "
                         "looks like %s, and a twitter field exists "
                         "elsewhere - reorder, or Inspect and map "
                         "manually; fields in order: %s"
                         % (pos + 1, field["index"] + 1,
                            field["label"] or field["entry"],
                            field["semantic"], field_listing(fields)))]
            explicit[pos] = field
    resolved = []
    for pos, row in enumerate(rows0):
        field = explicit[pos]
        if any(r["field"]["entry"] == field["entry"] for r in resolved):
            return [(1, "aborted", "template maps entry.%s twice; fields: %s"
                     % (field["entry"], field_listing(fields)))]
        if _blocked_label(field["label"], allow_screenshot=(row["kind"] == "image")):
            return [(1, "aborted", "blocked field label: %s" % field["label"])]
        if row["kind"] == "image" and field["kind"] != "file" and field["semantic"] != "screenshot":
            return [(1, "aborted", "image field mapped to non-file field %r; fields: %s"
                     % (field["label"], field_listing(fields)))]
        if row["kind"] != "image" and field["kind"] == "file":
            return [(1, "aborted", "file field %r needs the image field; fields: %s"
                     % (field["label"], field_listing(fields)))]
        resolved.append({"field": field, "kind": row["kind"]})
    mapped = {r["field"]["entry"] for r in resolved}
    missing = [f for f in fields if f.get("required") and f["entry"] not in mapped]
    if missing:
        return [(1, "aborted", "required field(s) unmapped: %s; fields in order: %s"
                 % (", ".join(f["label"] or f["entry"] for f in missing),
                    field_listing(fields)))]
    order = sorted(range(len(resolved)), key=lambda i: resolved[i]["field"]["index"])
    has_image = any(r["kind"] == "image" for r in resolved)
    dedup = dedup or Dedup()
    results = []
    for n, it in enumerate(iterations):
        parts = []
        for i in order:
            f = resolved[i]["field"]; v = it[i]["value"]
            shown = (v.get("name", "image") if isinstance(v, dict) else v)
            parts.append("#%d %s [%s] <- %s: %s" % (f["index"] + 1,
                         f["label"] or f["entry"], f["semantic"],
                         it[i]["kind"], shown))
        preview = "loop %d/%d: %s" % (n + 1, len(iterations), " | ".join(parts))
        if has_image:
            if dry_run:
                results.append((0, "dry_run", preview + " || " + SCREENSHOT_ABORT))
            else:
                results.append((1, "aborted", SCREENSHOT_ABORT + " Mapping was: " + preview))
            continue
        if dry_run:
            results.append((0, "dry_run", "would submit " + preview)); continue
        key = dedup_key(url, "\x00".join(str(it[i]["value"]) for i in order))
        if not dedup.claim(key, url):
            results.append((2, "dedup", "same form + values already submitted | " + preview)); continue
        pairs = [("entry.%s" % resolved[i]["field"]["entry"], str(it[i]["value"])) for i in order]
        ok, detail, unknown = submit_pairs(final_url, pairs, opener=opener)
        dedup.finish(key, "submitted" if ok else ("unknown" if unknown else "aborted_pre_submit"), detail)
        log({"form": form_key(url), "outcome": "submitted" if ok else "failed", "detail": preview})
        results.append((0, "submitted", detail + " | " + preview) if ok else (1, "failed", detail + " | " + preview))
    return results


# -------------------------------------------------------------------- run

def fill(url, value, dry_run=False, label_contains=None, dedup=None):
    """Back-compat single-primary fill (auto semantics)."""
    return fill_multi(url, value, dry_run=dry_run,
                      label_contains=label_contains, dedup=dedup)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("url")
    p.add_argument("value")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--twitter", default=None,
                   help="twitter/x link or @handle for twitter field")
    p.add_argument("--label-contains", default=None,
                   help="abort unless the field label contains this")
    p.add_argument("--reset-dedup", action="store_true",
                   help="clear dedup for this form+value and exit")
    a = p.parse_args(argv)
    if a.reset_dedup:
        existed = Dedup().reset(dedup_key(a.url, a.value))
        print("dedup reset" if existed else "no dedup record")
        return 0
    code, outcome, detail = fill_multi(
        a.url, a.value, twitter=a.twitter, dry_run=a.dry_run,
        label_contains=a.label_contains)
    print("%s: %s" % (outcome, detail))
    return code


if __name__ == "__main__":
    sys.exit(main())
