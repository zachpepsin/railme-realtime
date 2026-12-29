"""patco_discover_fetch.py - the polite, safe fetch layer around patco_discover.discover().

One run:
  * one GET of schedules.asp;
  * one conditional GET (If-None-Match / If-Modified-Since) per link in the special section(s), per regular-timetable
    link, and per tracked file (handed off last run, patco_discover.tracked_items) that the page now links only
    outside the special section(s), so that a carried file's metadata stays current. The requests are sequential,
    at least 1.5 s apart;
  * a tracked file gone from the page is not fetched: its last cached record is handed to discover();
  * URLs in the owner's suppress list are never fetched.
Files are cached by sha256 (DIR/files/<sha256>/body.bin, indexed in DIR/file_index.json). The metadata of each PDF
(title line, first-page text, per-page text hashes, headsign directions) is extracted in a separate `python -I`
subprocess with CPU, memory and time limits, so a hostile PDF cannot touch this process.
Writes DIR/discover_state.json and the result (default DIR/discover_result.json; fields in docs/DISCOVERY.md).
patco_hourly.py calls run() for a live run.

usage:
  python -I patco_discover_fetch.py --state-dir DIR [--page-url URL] [--offline-page FILE --fetched-at ISO]
                                    [--no-file-fetch | --cache-only] [--known-hosts h1,h2] [--out result.json]
                                    [--horizon-days 7] [--suppress-file URLS.json]
  python -I patco_discover_fetch.py --pdf-meta FILE          (internal: prints JSON metadata)
  --cache-only   no network at all: every candidate URL is answered from DIR/file_index.json + DIR/files/
                 (a replay of an earlier run; URLs never fetched stay "unfetched"); needs --offline-page
  --horizon-days the carry window for tracked files, in days (>= 0; 0 = today only; see docs/DISCOVERY.md)

Safety rules (all enforced here, before anything is parsed):
  * scheme https. An http:// link (or page URL) is tried as https:// first (same host and path; an explicit :80 is
    dropped). Plain http is used only as a fallback when the https attempt fails (network/TLS error or an HTTP
    status other than 200/304), and only for a host in the known-hosts list (the configured seed, default
    www.ridepatco.org, ridepatco.org, www.drpa.org, drpa.org, plus the hosts discovery has already learned in its
    state). The same holds for every redirect hop: an http hop is allowed only to a known host, and an https->http
    redirect is always refused;
  * ports 80/443 only; a port that is not 1 to 5 ASCII digits in 1..65535 is refused first (patco_discover.port_ok);
  * every hop's host must resolve only to public (global) IP addresses, so no runner-internal or metadata IPs (the
    DNS check runs again for every hop). The connection itself resolves the name once, refuses unless every address
    is public, and connects to one of exactly those addresses, so a DNS-rebinding answer cannot slip in between the
    check and the connect. Proxies from the environment are not used;
  * every URL is made request-safe with patco_discover.safe_url before use (raw spaces, non-ASCII and other unsafe
    characters percent-encoded; existing %XX escapes kept), so http.client never sees a raw space;
  * at most 3 redirects, each re-checked; 20 s timeout; 15 MB cap (streamed, aborted beyond the cap);
  * a 200 body shorter (or longer) than its Content-Length is an error, not a page or file (http.client does not
    raise on a short body). A fetched schedules page counts only when it is a 200 HTML page of more than 1000 bytes,
    has </html> in its last 4 KB and is not the Sucuri firewall's "Access Denied" page; otherwise the page status is
    fetch_failed;
  * a file is a PDF only if its bytes start with %PDF (Content-Type is recorded, never trusted). A PDF without a
    %%EOF trailer, or with no readable page, gets a meta_error (discovery: pdf_meta_failed, alert only, retried
    every run);
  * nothing downloaded is executed; PDFs are opened only by PyMuPDF in the metadata subprocess.
"""
import datetime as dt
import hashlib
import http.client
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from urllib.parse import urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import patco_discover as P  # noqa: E402  (pure; also gives safe_url / url_key)

UA = "patco-special-schedule-discovery-prototype/0.1"  # generic: no project/owner details in requests
MAX_BYTES = 15 * 1024 * 1024
TIMEOUT = 20
PAUSE = 1.5
DEFAULT_KNOWN = ["www.ridepatco.org", "ridepatco.org", "www.drpa.org", "drpa.org"]


# ------------------------------------------------------------------------------------ PDF metadata (subprocess)
def pdf_meta_inproc(path):
    import fitz  # PyMuPDF
    doc = fitz.open(path)
    pages = []
    for p in doc:
        pages.append(p.get_text())
    first = pages[0] if pages else ""
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in first.splitlines()]
    lines = [ln for ln in lines if ln]
    title = None
    # tolerant of typos such as "Sundayy" or "Thurs." (the weekday is re-checked against the date later)
    rx = re.compile(r"(?i)\b(mon|tue|wed|thu|fri|sat|sun)[a-z]*\.?\W{0,3}\d{1,2}/\d{1,2}")
    for ln in lines:
        if rx.search(ln):
            title = ln
            break
    if title is None:
        for ln in lines:
            if re.search(r"(?i)\b(monday\s+(through|thru)\s+friday|saturday|sunday|weekday)", ln):
                title = ln
                break
    norm = [hashlib.sha256(re.sub(r"\s+", " ", t).strip().encode()).hexdigest() for t in pages]
    alltxt = "\n".join(pages)
    dirs = []
    if re.search(r"(?i)\bto\s+philadelphia\b|\bwestbound\b", alltxt):
        dirs.append("westbound")
    if re.search(r"(?i)\bto\s+lindenwold\b|\beastbound\b", alltxt):
        dirs.append("eastbound")
    eff = re.findall(r"(?i)effective\s+(\d{1,2}/\d{1,2}/\d{2,4})", alltxt)
    return {"pages": len(pages), "title": title, "title_text": first[:1500], "page_text_sha": norm,
            "directions": sorted(dirs), "directions_source": "headsign_text", "effective": sorted(set(eff))}


PDF_EOF_TAIL = 1024   # in all 51 archived PATCO PDFs the last %%EOF is at most 7 bytes from the end


def pdf_meta(path, timeout=60):
    """Run pdf_meta_inproc in an isolated child (python -I, CPU and memory limits, wall timeout). A file without a
    %%EOF trailer in its last PDF_EOF_TAIL bytes, or one the child reads as 0 pages, gets a meta_error: a truncated
    PDF must not pass as 'a PDF without a dated title'."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - PDF_EOF_TAIL))
            tail = fh.read()
    except OSError as e:
        return {"meta_error": "unreadable: %s" % e}
    if b"%%EOF" not in tail:
        return {"meta_error": "no %%%%EOF trailer in the last %d bytes (truncated PDF?)" % PDF_EOF_TAIL}
    def limits():
        try:
            import resource
            resource.setrlimit(resource.RLIMIT_CPU, (30, 30))
            resource.setrlimit(resource.RLIMIT_AS, (2 * 1024 ** 3, 2 * 1024 ** 3))
        except Exception:
            pass
    try:
        out = subprocess.run([sys.executable, "-I", os.path.abspath(__file__), "--pdf-meta", os.path.abspath(path)],
                             capture_output=True, timeout=timeout, preexec_fn=limits, cwd="/")
    except subprocess.TimeoutExpired:
        return {"meta_error": "timeout"}
    if out.returncode != 0:
        return {"meta_error": "exit %d: %s" % (out.returncode, out.stderr.decode(errors="replace")[-300:])}
    try:
        m = json.loads(out.stdout)
    except ValueError:
        return {"meta_error": "bad json"}
    if not m.get("pages"):
        return dict(m, meta_error="the PDF has no readable page")
    return m


def meta_usable(m):
    """A stored metadata record that may be reused for the same bytes (a record with 0 pages counts as failed)."""
    return bool(m) and not m.get("meta_error") and bool(m.get("pages"))


def sniff(b):
    if b[:5] == b"%PDF-" or b[:4] == b"%PDF":
        return "pdf"
    if b[:3] == b"\xff\xd8\xff" or b[:8] == b"\x89PNG\r\n\x1a\n" or b[:6] in (b"GIF87a", b"GIF89a"):
        return "image"
    head = b[:512].lstrip().lower()
    if head.startswith(b"<") or b"<html" in head:
        return "html"
    return "other"


# ------------------------------------------------------------------------------------ safe HTTP
class FetchError(Exception):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def _public_addrinfo(host, port):
    """getaddrinfo(host, port) where EVERY address must be global (public); FetchError otherwise."""
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror as e:
        raise FetchError("dns: %s" % e)
    if not infos:
        raise FetchError("dns: no address for %s" % host)
    for fam, _, _, _, sa in infos:
        ip = ipaddress.ip_address(str(sa[0]).split("%", 1)[0])
        if not ip.is_global:
            raise FetchError("host %s resolves to non-public %s" % (host, ip))
    return infos


def _check_host(url):
    s = urlsplit(url)
    if s.scheme not in ("https", "http"):
        raise FetchError("scheme %s not allowed" % s.scheme)
    if not P.port_ok(url):      # ':+80', ':1_0', ':0', ':' are not ports
        raise FetchError("port in %r not allowed" % (s.netloc,))
    port = s.port or (443 if s.scheme == "https" else 80)
    if port not in (80, 443):
        raise FetchError("port %s not allowed" % port)
    if not s.hostname:
        raise FetchError("no host")
    _public_addrinfo(s.hostname, port)


def _vetted_connection(address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None):
    """Replacement for socket.create_connection in the default opener's connections (guards against DNS rebinding).
    The name is resolved HERE, every address it gives must be public, and the socket connects to one of exactly those
    addresses (no second lookup between the check and the connect); the connected peer is checked once more."""
    host, port = address
    infos = _public_addrinfo(host, port)
    err = None
    for fam, _, proto, _, sa in infos:
        sock = None
        try:
            sock = socket.socket(fam, socket.SOCK_STREAM, proto)
            if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(sa)
            peer = ipaddress.ip_address(str(sock.getpeername()[0]).split("%", 1)[0])
            if not peer.is_global:
                raise FetchError("connected to non-public %s for %s" % (peer, host))
            return sock
        except FetchError:
            if sock is not None:
                sock.close()
            raise
        except OSError as e:
            err = e
            if sock is not None:
                sock.close()
    raise err if err is not None else OSError("could not connect to %s" % host)


class _VettedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self._create_connection = _vetted_connection


class _VettedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self._create_connection = _vetted_connection   # HTTPSConnection.connect: this socket, then TLS with SNI = host


class _VettedHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_VettedHTTPConnection, req)


class _VettedHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        # The default TLS context checks the certificate and the host name. Don't pass check_hostname: Python 3.12
        # removed it (and the handler's _check_hostname), so every https fetch failed with an AttributeError
        return self.do_open(_VettedHTTPSConnection, req, context=self._context)


def default_opener():
    """The opener safe_get uses unless one is injected (tests): no automatic redirects (each hop is re-checked), no
    proxies from the environment (a proxy would connect to an address we never checked), and connections only to the
    addresses checked at connect time (_vetted_connection)."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _VettedHTTPHandler, _VettedHTTPSHandler,
                                       _NoRedirect)


def _host(url):
    return (urlsplit(url).hostname or "").lower()


def https_form(url):
    """http://host[:80]/p?q -> https://host/p?q (other URLs unchanged)."""
    s = urlsplit(url)
    if s.scheme.lower() != "http":
        return url
    netloc = s.netloc
    if s.port == 80:
        netloc = netloc.rsplit(":", 1)[0]
    return urllib.parse.urlunsplit(("https", netloc, s.path, s.query, s.fragment))


def request_line_ok(url):
    """Would http.client accept this URL's request line? (the checks putrequest applies: no control
    characters or spaces in host/path, ASCII only). Builds the urllib Request; makes no connection."""
    try:
        req = urllib.request.Request(url)
        conn = http.client.HTTPConnection("example.invalid")      # never connected
        conn._validate_host(req.host)
        conn._validate_path(req.selector)
        ("GET %s HTTP/1.1" % req.selector).encode("ascii")
        req.host.encode("ascii")
        return True, None
    except (http.client.InvalidURL, UnicodeError, ValueError) as e:
        return False, "%s: %s" % (type(e).__name__, e)


def safe_get(url, headers=None, max_redirects=3, http_hosts=(), opener=None):
    """GET with manual redirects and checks. Returns dict(status, final_url, headers, body|None, error|None, hops).
    http_hosts: hosts for which a plain-http hop is allowed (default none: https only)."""
    opener = opener or default_opener()
    http_ok = set(h.lower() for h in http_hosts or ())
    hops = []
    cur = P.safe_url(url)
    for _ in range(max_redirects + 1):
        _check_host(cur)
        if urlsplit(cur).scheme == "http" and _host(cur) not in http_ok:
            return {"status": None, "final_url": cur, "headers": {}, "body": None, "hops": hops,
                    "error": "plain http to %s refused (not in the known-hosts list)" % _host(cur)}
        req = urllib.request.Request(cur, headers=dict({"User-Agent": UA, "Accept-Encoding": "identity"},
                                                       **(headers or {})))
        try:
            resp = opener.open(req, timeout=TIMEOUT)
            status, rh = resp.status, dict(resp.headers.items())
        except urllib.error.HTTPError as e:
            resp, status, rh = e, e.code, dict(e.headers.items()) if e.headers else {}
        if status in (301, 302, 303, 307, 308):
            loc = rh.get("Location") or rh.get("location")
            if not loc:
                return {"status": status, "final_url": cur, "headers": rh, "body": None, "hops": hops,
                        "error": "redirect without Location"}
            nxt = P.safe_url(urllib.parse.urljoin(cur, loc))
            if urlsplit(cur).scheme == "https" and urlsplit(nxt).scheme == "http":
                return {"status": status, "final_url": nxt, "headers": rh, "body": None, "hops": hops,
                        "error": "https->http redirect refused"}
            hops.append((status, nxt))
            cur = nxt
            continue
        body = None
        if status == 200:
            chunks, n = [], 0
            while True:
                c = resp.read(65536)
                if not c:
                    break
                n += len(c)
                if n > MAX_BYTES:
                    return {"status": status, "final_url": cur, "headers": rh, "body": None, "hops": hops,
                            "error": "larger than %d bytes" % MAX_BYTES}
                chunks.append(c)
            body = b"".join(chunks)
            cl = (rh.get("Content-Length") or rh.get("content-length") or "").strip()
            if cl.isdigit() and int(cl) != len(body):   # truncated (or padded) transfer
                return {"status": status, "final_url": cur, "headers": rh, "body": None, "hops": hops,
                        "error": "body is %d bytes but Content-Length says %s (truncated transfer)" % (len(body), cl)}
        return {"status": status, "final_url": cur, "headers": rh, "body": body, "hops": hops, "error": None}
    return {"status": None, "final_url": cur, "headers": {}, "body": None, "hops": hops, "error": "too many redirects"}


def _attempt(get, url, headers, http_hosts):
    try:
        return get(url, headers, http_hosts=http_hosts)
    except FetchError as e:
        return {"status": None, "error": str(e), "final_url": url, "headers": {}, "body": None, "hops": []}
    except Exception as e:  # network errors (DNS/TLS/timeout/refused)
        return {"status": None, "error": "%s: %s" % (type(e).__name__, e), "final_url": url, "headers": {},
                "body": None, "hops": []}


def get_upgraded(url, headers=None, known_hosts=(), get=None):
    """https first for an http:// URL; plain-http fallback only for a known host. Never raises.
    Returns the safe_get dict plus 'attempts' [{url, status, error}] and 'http_fallback' (bool)."""
    get = get or safe_get
    url = P.safe_url(url)
    known = set(h.lower() for h in known_hosts or ())
    attempts = []
    try:
        if not P.port_ok(url):  # ':+80', ':1_0', ':0', ':', non-ASCII digits: refused before any request
            raise ValueError("port not 1 to 5 ASCII digits in 1..65535")
        is_http = urlsplit(url).scheme.lower() == "http"
        up = https_form(url) if is_http else url
    except ValueError as e:     # e.g. a bad port: "never raises" holds for every URL
        err = "unusable URL (%s)" % e
        return {"status": None, "error": err, "final_url": url, "headers": {}, "body": None, "hops": [],
                "attempts": [{"url": url, "status": None, "error": err}], "http_fallback": False}
    if is_http:
        r = _attempt(get, up, headers, known)
        attempts.append({"url": up, "status": r["status"], "error": r["error"]})
        if r["error"] is None and r["status"] in (200, 304):
            r.update(attempts=attempts, http_fallback=False)
            return r
        if _host(url) in known:
            r2 = _attempt(get, url, headers, known)
            attempts.append({"url": url, "status": r2["status"], "error": r2["error"]})
            r2.update(attempts=attempts, http_fallback=True)
            return r2
        r = dict(r, error=(r["error"] or "HTTP %s" % r["status"]) +
                 "; plain-http fallback refused: %s is not in the known-hosts list" % _host(url))
        r.update(attempts=attempts, http_fallback=False)
        return r
    r = _attempt(get, url, headers, known)
    attempts.append({"url": url, "status": r["status"], "error": r["error"]})
    r.update(attempts=attempts, http_fallback=False)
    return r


# ------------------------------------------------------------------------------------ cache
class Cache:
    def __init__(self, d):
        self.d = d
        os.makedirs(os.path.join(d, "files"), exist_ok=True)
        p = os.path.join(d, "file_index.json")
        idx = {}
        if os.path.exists(p):
            with open(p) as fh:
                idx = json.load(fh)
        # an index key may be a raw URL ("a b.pdf"), e.g. in an older cache: re-key by url_key; on a clash keep
        # the most recent record (fetched_at), ties broken by key order
        self.idx = {}
        for k in sorted(idx):
            kk = P.url_key(k)
            if kk not in self.idx or (idx[k].get("fetched_at") or "") > (self.idx[kk].get("fetched_at") or ""):
                self.idx[kk] = dict(idx[k], url=kk) if idx[k].get("url") == k else idx[k]

    def get(self, url):
        return self.idx.get(P.url_key(url))

    def save(self):
        with open(os.path.join(self.d, "file_index.json"), "w") as fh:
            json.dump(self.idx, fh, indent=1, sort_keys=True)

    def file_path(self, sha):
        """Absolute path of the cached body for sha (no side effects)."""
        return os.path.abspath(os.path.join(self.d, "files", sha, "body.bin"))

    def path(self, sha):
        # one directory per distinct download (content-addressed), never shared with code
        d = os.path.join(self.d, "files", sha)
        os.makedirs(d, exist_ok=True)
        return os.path.join(d, "body.bin")


def fetch_file(url, cache, now_iso, known_hosts=DEFAULT_KNOWN, get=None):
    url = P.url_key(url)
    prev = cache.get(url)
    hdr = {}
    if prev and prev.get("sha256") and os.path.exists(cache.file_path(prev["sha256"])):
        if prev.get("etag"):
            hdr["If-None-Match"] = prev["etag"]
        if prev.get("last_modified"):
            hdr["If-Modified-Since"] = prev["last_modified"]
    r = get_upgraded(url, hdr, known_hosts, get)
    rec = {"url": url, "fetched_at": now_iso, "status": r["status"], "final_url": r["final_url"],
           "content_type": r["headers"].get("Content-Type") or r["headers"].get("content-type"),
           "hops": r["hops"], "error": r["error"], "attempts": r["attempts"], "http_fallback": r["http_fallback"]}
    if r["status"] == 304 and prev:
        rec.update({k: prev.get(k) for k in ("sha256", "bytes", "kind", "etag", "last_modified", "meta")})
        rec["not_modified"] = True
        if rec.get("kind") == "pdf" and not meta_usable(rec.get("meta")):
            rec["meta"] = pdf_meta(cache.path(rec["sha256"]))      # retry a failed extraction from the cache
    elif r["status"] == 200 and r["body"] is not None:
        b = r["body"]
        sha = hashlib.sha256(b).hexdigest()
        p = cache.path(sha)
        if not os.path.exists(p):
            with open(p, "wb") as f:
                f.write(b)
        rec.update(sha256=sha, bytes=len(b), kind=sniff(b), etag=r["headers"].get("ETag") or r["headers"].get("etag"),
                   last_modified=r["headers"].get("Last-Modified") or r["headers"].get("last-modified"))
        if prev and prev.get("sha256") == sha and meta_usable(prev.get("meta")):
            rec["meta"] = prev["meta"]
        elif rec["kind"] == "pdf":
            rec["meta"] = pdf_meta(p)
    elif prev and prev.get("sha256"):
        # transient failure: keep serving the last good copy, flagged stale
        rec.update({k: prev.get(k) for k in ("sha256", "bytes", "kind", "etag", "last_modified", "meta")})
        rec["stale_after_error"] = True
    cache.idx[url] = rec
    return rec


def files_entry(rec, cache=None):
    """Fetch record -> the FileMeta shape patco_discover.discover() expects (local_path needs the cache)."""
    m = rec.get("meta") or {}
    e = {"status": rec.get("status"), "error": rec.get("error"), "final_url": rec.get("final_url"),
         "content_type": rec.get("content_type"), "kind": rec.get("kind"), "bytes": rec.get("bytes"),
         "sha256": rec.get("sha256"), "title": m.get("title"), "title_text": m.get("title_text"),
         "page_text_sha": m.get("page_text_sha"), "directions": m.get("directions"),
         "effective": m.get("effective")}
    if rec.get("stale_after_error") or rec.get("not_modified"):
        e["status"] = 200
        e["error"] = None
        e["stale"] = bool(rec.get("stale_after_error"))
    if m.get("meta_error"):
        e["meta_error"] = m["meta_error"]
    if cache is not None and rec.get("sha256"):
        p = cache.file_path(rec["sha256"])
        e["local_path"] = p if os.path.exists(p) else None
    return e


def add_tracked_from_cache(files, cache, prev, today, horizon_days):
    """A tracked file of the previous run (service date yesterday or later) that is not among this run's candidates
    (gone from the page) is not fetched: its last cached record is handed to discover(), so that a carried entry keeps
    its file metadata (with no cached record, discover() uses the metadata stored in its state). Yesterday's files
    are included because discover() still carries them, for that service day's trains after midnight. Returns the
    keys added."""
    added = []
    for k in sorted(P.tracked_items(prev, today, horizon_days, since=today - dt.timedelta(days=1))):
        if k in files or P.url_key(k) in {P.url_key(u) for u in files}:
            continue
        rec = cache.get(k)
        if rec:
            files[k] = files_entry(rec, cache)
            added.append(k)
    return added


_SURROGATE_RX = re.compile("[\ud800-\udfff]")


def valid_suppress_list(data, where="suppress list"):
    """Check the owner's suppress entries: a list of strings without lone surrogates (a JSON escape such as "\\udc80"
    is valid JSON but not text, and discovery cannot handle it). Returns the sorted, stripped, de-duplicated non-empty
    entries; raises ValueError otherwise."""
    if not isinstance(data, list) or not all(isinstance(x, str) for x in data):
        raise ValueError("%s is not a JSON list of URL strings" % where)
    bad = [i for i, x in enumerate(data) if _SURROGATE_RX.search(x)]
    if bad:
        raise ValueError("%s: entr%s %s contain%s a lone surrogate escape (\\ud800-\\udfff), which is not text"
                         % (where, "y" if len(bad) == 1 else "ies", ", ".join(str(i + 1) for i in bad[:10]),
                            "s" if len(bad) == 1 else ""))
    return sorted(set(x.strip() for x in data if x.strip()))


def load_suppress_file(path):
    """The owner's suppress file: a JSON list of URL strings in UTF-8 (a byte-order mark is accepted, as some Windows
    editors save one). Returns valid_suppress_list() of it, so a list with a lone surrogate is refused. An empty path
    or a path that does not exist gives []. A file that is not a valid list raises ValueError; the caller decides
    what to do. patco_hourly.py opens an issue and keeps using the last valid list, both for an invalid file and for
    a path that does not exist (it checks that before calling this function)."""
    if not path or not os.path.exists(path):
        return []
    with open(path, "rb") as fh:
        data = json.loads(fh.read().decode("utf-8-sig"))
    return valid_suppress_list(data, path)


# ------------------------------------------------------------------------------------ run
def run(args):
    os.makedirs(args.state_dir, exist_ok=True)
    cache = Cache(args.state_dir)
    sp = os.path.join(args.state_dir, "discover_state.json")
    prev = None
    if os.path.exists(sp):
        with open(sp) as fh:
            prev = json.load(fh)
    seed = args.known_hosts.split(",") if args.known_hosts else DEFAULT_KNOWN
    known = sorted(set(h.lower() for h in seed) | set((prev or {}).get("known_hosts") or []))
    requests = 0
    if args.offline_page:
        with open(args.offline_page, "rb") as fh:
            html = fh.read()
        now = dt.datetime.fromisoformat(args.fetched_at)
        page_ok = True
    else:
        now = dt.datetime.now(dt.timezone.utc)
        r = get_upgraded(args.page_url, None, known)
        requests += len(r["attempts"])
        html = r["body"] or b""
        page_ok = (r["status"] == 200 and sniff(html) == "html" and b"Sucuri WebSite Firewall - Access Denied"
                   not in html and len(html) > 1000
                   and b"</html>" in html[-4096:].lower())   # the whole page arrived
        if not page_ok:
            html = b""
    hd = getattr(args, "horizon_days", None)   # 0 is a valid horizon (today only); only None means the default 7
    horizon = 7 if hd is None else int(hd)
    if horizon < 0:
        raise ValueError("horizon_days must be >= 0, got %d" % horizon)
    suppress = list(getattr(args, "suppress_urls", None) or [])
    cfg = {"known_hosts": seed, "horizon_days": horizon, "suppress_urls": suppress}
    if getattr(args, "static_folder", None):   # set by patco_hourly.py
        cfg["static_folder"] = args.static_folder
    if getattr(args, "sticky_new_hosts", False):
        cfg["sticky_new_hosts"] = True
    if getattr(args, "require_html_end", False):
        cfg["require_html_end"] = True
    today = now.astimezone(P.TZ).date()
    # tracked files linked only outside the special section(s) are candidates too (kept current)
    urls, tt = P.candidate_urls(html, args.page_url, prev, today, horizon, suppress) if html else ([], [])
    files = {}
    if args.cache_only:
        for u in tt + [x for x in urls if x not in tt]:
            rec = cache.get(u)
            if rec:
                files[u] = files_entry(rec, cache)
    elif not args.no_file_fetch:
        for u in tt + [x for x in urls if x not in tt]:
            time.sleep(PAUSE)
            rec = fetch_file(u, cache, now.isoformat(), known)
            requests += len(rec["attempts"])
            files[u] = files_entry(rec, cache)
        cache.save()
    add_tracked_from_cache(files, cache, prev, today, horizon)
    reg = []
    for u in tt:
        reg += files.get(u, {}).get("page_text_sha") or []
    cfg["regular_page_text_sha"] = sorted(set(reg))
    res = P.discover(html, args.page_url, now, files, prev, cfg)
    if not page_ok:
        res["page_status"] = "fetch_failed"
    res["requests_this_run"] = requests
    with open(sp, "w") as fh:
        json.dump(res["state"], fh, indent=1, sort_keys=True)
    out = args.out or os.path.join(args.state_dir, "discover_result.json")
    with open(out, "w") as fh:
        json.dump(res, fh, indent=1, sort_keys=True)
    print(json.dumps({"page_status": res["page_status"], "requests": requests, "publish": [
        {k: p[k] for k in ("service_date", "url", "mode", "status", "alert_only_reason")} for p in res["publish"]],
        "issues": res["issue_keys"]}, indent=1))


def nonneg_int(v):
    """argparse type: an integer >= 0 (so --horizon-days -1 is refused)."""
    import argparse
    try:
        n = int(v)
    except ValueError:
        raise argparse.ArgumentTypeError("not an integer: %r" % v)
    if n < 0:
        raise argparse.ArgumentTypeError("must be >= 0: %r" % v)
    return n


def main():
    import argparse
    if len(sys.argv) == 3 and sys.argv[1] == "--pdf-meta":
        print(json.dumps(pdf_meta_inproc(sys.argv[2])))
        return
    ap = argparse.ArgumentParser()
    ap.add_argument("--state-dir", required=True)
    ap.add_argument("--page-url", default="https://www.ridepatco.org/schedules/schedules.asp")
    ap.add_argument("--offline-page")
    ap.add_argument("--fetched-at")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--no-file-fetch", action="store_true")
    g.add_argument("--cache-only", action="store_true", help="answer every file from the cache; no network")
    ap.add_argument("--known-hosts")
    ap.add_argument("--out")
    ap.add_argument("--horizon-days", type=nonneg_int, default=7, help="carry window for tracked files, in days (>= 0)")
    ap.add_argument("--suppress-file", help="owner suppress list (a JSON list of URLs)")
    a = ap.parse_args()
    a.suppress_urls = load_suppress_file(a.suppress_file)
    if a.cache_only and not a.offline_page:
        ap.error("--cache-only needs --offline-page (no network at all)")
    run(a)


if __name__ == "__main__":
    main()
