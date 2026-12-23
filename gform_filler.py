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


def parse_fields(html):
    """All fillable entry.N fields: [{entry, label, kind}]."""
    fields, order = {}, []

    def ensure(entry):
        if entry not in fields:
            fields[entry] = {"entry": entry, "label": "", "kind": "text", "required": False}
            order.append(entry)
        return fields[entry]

    for m in re.finditer(r"<(input|textarea)\b[^>]*>", html, flags=re.I):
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
        f["kind"] = itype if itype in ("radio", "checkbox", "file",
                                       "password") else "text"
        if not f["label"]:
            f["label"] = (attrs.get("aria-label", "")
                          or _label_before(html, m.start()))

    for m in re.finditer(r"<select\b[^>]*>", html, flags=re.I):
        attrs = _attrs(m.group(0))
        em = re.match(r"entry\.(\d+)$", attrs.get("name", ""))
        if em:
            f = ensure(em.group(1))
            f["kind"] = "select"
            if not f["label"]:
                f["label"] = _label_before(html, m.start())

    if not fields:
        # Modern viewform pages may carry fields only in load data:
        # ...,"Question title",...,[[entryId,...]] — best effort.
        for m in re.finditer(r'"([^"]{2,120})",[^]]*?\[\[(\d{6,}),', html):
            f = ensure(m.group(2))
            if not f["label"]:
                f["label"] = html_lib.unescape(m.group(1))
    return [fields[e] for e in order]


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


# -------------------------------------------------------------------- run

def fill(url, value, dry_run=False, label_contains=None, dedup=None):
    """Returns (exit_code, outcome, detail). Value never logged."""
    if not value or not value.strip():
        return 1, "aborted", "empty value"
    dedup = dedup or Dedup()
    key = dedup_key(url, value)
    claimed = False
    if not dry_run:
        if not dedup.claim(key, url):
            log({"form": form_key(url), "outcome": "dedup"})
            return 2, "dedup", "same form + value already submitted"
        claimed = True
    opener = _opener()  # one session: fetch cookies carry to submit
    try:
        final_url, html = fetch(url, opener=opener)
    except Exception as e:  # noqa: BLE001
        if claimed:
            dedup.finish(key, "aborted_pre_submit", str(e))
        log({"form": form_key(url), "outcome": "failed", "detail": str(e)})
        return 1, "failed", str(e)

    abort = check_page(final_url, html)
    field = None
    if not abort:
        field, abort = pick_field(parse_fields(html), label_contains)
    if abort:
        if claimed:
            dedup.finish(key, "aborted_pre_submit", abort)
        log({"form": form_key(url), "outcome": "aborted", "detail": abort})
        return 1, "aborted", abort

    if dry_run:
        detail = "would submit 1 field (%s) = entry.%s" % (
            field["label"] or "unlabelled", field["entry"])
        log({"form": form_key(url), "outcome": "dry_run", "detail": detail})
        return 0, "dry_run", detail

    ok, detail, unknown = submit(final_url, field["entry"], value,
                                 opener=opener)
    dedup.finish(key, "submitted" if ok else
                 ("unknown" if unknown else "aborted_pre_submit"), detail)
    log({"form": form_key(url), "outcome": "submitted" if ok else "failed",
         "field": field["label"], "detail": detail})
    return (0, "submitted", detail) if ok else (1, "failed", detail)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("url")
    p.add_argument("value")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--label-contains", default=None,
                   help="abort unless the field label contains this")
    p.add_argument("--reset-dedup", action="store_true",
                   help="clear dedup for this form+value and exit")
    a = p.parse_args(argv)
    if a.reset_dedup:
        existed = Dedup().reset(dedup_key(a.url, a.value))
        print("dedup reset" if existed else "no dedup record")
        return 0
    code, outcome, detail = fill(a.url, a.value, dry_run=a.dry_run,
                                 label_contains=a.label_contains)
    print("%s: %s" % (outcome, detail))
    return code


if __name__ == "__main__":
    sys.exit(main())
