"""patco_discover.py - find PATCO's special-schedule PDFs on its schedules page and decide what to publish.

discover() reads the schedules page, finds the Special Schedule(s) section(s), decides each listed file's service
date (patco_dates.py), groups the files by date and returns the hand-off for patco_build_feed.py, the owner
notifications and the state for the next run. It assumes nothing about URL formats. docs/DISCOVERY.md describes the
hand-off and these rules in more detail.

Nothing here does I/O. The same inputs always give the same output (lists are sorted). Downloaded pages and PDFs are
data only; nothing in them is executed.

Pure core
---------
    discover(page_html, page_url, fetched_at, files=None, prev_state=None, cfg=None) -> dict

  page_html   bytes|str of https://www.ridepatco.org/schedules/schedules.asp (other listing pages work too: the
              2015-18 alerts.asp and the June-2025 drpa.org/patco/ stand-in site)
  page_url    URL the HTML came from (relative links are resolved against it)
  fetched_at  aware datetime of the fetch (America/New_York is used for "today" and as the date-rule reference)
  files       {url: FileMeta} produced by the fetch layer (patco_discover_fetch.py); {} or None offline.
              Keys may be the encoded or the raw form of a URL (both are matched, see "URLs" below).
              FileMeta keys (all optional): status (int|None), error (str), final_url, content_type,
              kind ('pdf'|'html'|'image'|'other'), bytes, sha256, title (PDF title line),
              title_text (first-page text, for the regular-timetable check), page_text_sha (list),
              directions (['eastbound','westbound'] tables found), highlight_directions,
              effective (e.g. '12/1/2025' if the PDF says EFFECTIVE ...), meta_error (PDF text extraction failed),
              local_path (absolute path of the cached bytes), stale (last good copy kept after an error)
  prev_state  the 'state' member of the previous result, or None (older states, e.g. from discover-1 or without
              a stored hand-off, still work)
  cfg         all keys optional, defaults shown:
              {'known_hosts': [], 'regular_page_text_sha': [], 'hold_new_hosts': False,
               'unrecognized_runs_before_issue': 3, 'fetch_fail_runs_before_issue': 2,
               'date_conflict_policy': 'alert_link_date' | 'hold', 'horizon_days': 7, 'withdraw_confirm_runs': 2,
               'suppress_urls': [], 'known_timetables': [],
               'static_folder': None, 'sticky_new_hosts': False, 'require_html_end': False}
              known_hosts and known_timetables are used when the state has none (known_hosts is also the seed for
              sticky_new_hosts). patco_hourly.py sets known_hosts, regular_page_text_sha, horizon_days
              (--horizon-days), suppress_urls (--suppress-file) and the last three (unset = off):
              static_folder     the RailMe prodCsvFolder in use (e.g. patco_20251201_faresV2): base_timetable_changed
                                is raised on EVERY run while a timetable linked on the page is dated (file name, else
                                the page's "Effective" date) after the folder's date, not only when its URL is first
                                seen
              sticky_new_hosts  new_host is raised on every authoritative run for each listed host that is not in
                                cfg known_hosts (the configured seed), not only on the run that first sees it
              require_html_end  page status 'truncated' (not authoritative) when </html> is not in the page's last
                                4 KB

Dates: the shared rule in patco_dates.py (decide_service_date) decides every item's service date from the PDF
title, the link text (else the item text) and the filename. Summary: title + link text agreeing is enough;
any two agreeing decide; a title-only or link-text-only date counts; a filename alone never counts (undated ->
issue); no two agreeing -> alert only on the link-text date + issue (cfg date_conflict_policy 'hold' -> nothing).
Several files for one date: highest _RevN of the same stem wins; identical bytes or the same URL collapse;
one-direction-each files are a direction split; anything else is alert-only (multiple_documents) + issue.

URLs: every href is resolved like a browser would (tab/CR/LF removed, "\\" read as "/" in http(s) paths) and
then percent-encoded (safe_url): characters outside RFC 3986 path/query/fragment characters, including raw
spaces and non-ASCII, are UTF-8 percent-encoded; existing %XX escapes and reserved characters are kept; a lone
"%" becomes %25; a non-ASCII host is IDNA-encoded. safe_url is idempotent and leaves URLs that are already clean
unchanged. An href that cannot be a URL (resolve_href returns None: unsplittable, bad port, characters outside
RFC 3986 in the authority) counts as no link, like a missing href, '#' or javascript:. State keys, file keys, the
fail counters and the known timetables are compared through url_key (= safe_url), so a key stored in the raw form
("a b.pdf") matches the encoded one ("a%20b.pdf"). norm_url (host without www. + percent-decoded path + encoded
query) is the looser key (http/https, www. and %-encoding all match) used for the owner suppress list and to match
one file linked in different places on the page.

Hand-off to the builder (schema "patco-discovery-handoff-1"; docs/DISCOVERY.md lists every field, with an example)
------------------------------------------------------------------------------------------------------------------
  result["publish"]: one self-contained entry per file to publish, sorted by (service_date, url):
    service_date        decided service date (YYYY-MM-DD); for an alert-only date conflict: the link-text date
    url, href           the listed URL, percent-encoded (the key used everywhere); the raw href on the page
    local_path          absolute path of the cached bytes (fetch layer) or null (offline / not fetched)
    mode                "pdf" (alert + trip updates may be built) | "alert_only"
    trip_updates_allowed  == (mode == "pdf")
    alert_only_reason   null | multiple_documents | fetch_failed | not_pdf | unfetched | pdf_meta_failed |
                        date_conflict_alert_only
    directions          directions this file covers (for split_by_direction: exactly one each)
    date                full patco_dates.decide_service_date result (status, basis, dissent, sources, notes, ...)
    carried             only on a carried entry (see "Tracked items" below): {"reason", "missing_runs"}
    also                final_url, sha256, bytes, http_status, kind, stale, meta_error, link_text, label, title,
                        status, status_group (use | use_alert_only), group_status (single | split_by_direction |
                        multiple_documents), date_sources (legacy copy of date.sources), advisory (other links of
                        the same item), change (new | content_changed | unchanged)
  result["publish_by_date"]: one entry per service date, sorted: service_date, mode ("pdf" | "alert_only" | "mixed"),
    trip_updates_allowed (all files of the date allow it), alert_only_reasons, date_status (weakest file date
    status), date_notes, group {status, urls, directions, superseded, revisions, revision_chosen, duplicates,
    unpublished} and files (the publish entries of that date).
  Dates older than yesterday (New York) are never in either list.

Page status
-----------
  result["authoritative"] is true for page status ok | ok_empty | ok_undated_only | ok_unlinked_only. For the other
  statuses (truncated | no_special_heading | dated_items_without_links | pointer_only | heading_without_items) the
  page was not understood: both lists are EMPTY, nothing is withdrawn, the previous state items are kept and the
  builder keeps its previous output. Every such status raises the one issue key page:not_authoritative (one outage,
  one issue): on the first run when the page arrived whole, its special section was found and a tracked special is
  dated today or later (the feed still holds it); otherwise after unrecognized_runs_before_issue runs in a row.
  dated_items_without_links: a dated line (yesterday or later) has no usable link and nothing with a link is listed,
  and either that line's date has no tracked file (nor a tracked file the owner suppressed, state owner_suppressed)
  or the section also has an undated text line ("Check back later.") or a pointer (a link to another page).
  Otherwise the page is understood (ok_unlinked_only when the section lists nothing else) and the tracked file of
  that line's date is carried listed_without_link, so the owner suppress file works.
  A line matching EMPTY_RX ("None at this time.", "regular schedule in effect", "cancelled", ...) says there is no
  special; a special section whose list is empty (<UL></UL>, empty <LI>) reads the same way (ok_empty).

Tracked items and carry
-----------------------
  Withdrawal protection applies only to TRACKED items (tracked_items): the previous run's hand-off entries (state
  'handoff'; an older state without one: its items) with a PUBLISHABLE status, a service date from yesterday
  through the date of the run that built that hand-off (state handoff_fetched_at) + horizon_days, and a URL that is
  not a regular-timetable link (timetable_urls). On an authoritative run, a tracked item that is no longer listed in
  the special section(s) is handled by the first rule that applies:
    - its URL is in suppress_urls: dropped (see "Owner suppress file").
    - another file is now listed for its date (not one published with it last time): replaced (revision or
      rename), not carried.
    - its date is still listed as a dated line WITHOUT a link, or one whose only links are the advisory links
      handed off with a tracked file of that date: carried, reason listed_without_link, while the line stays. Its
      nolink: issue says it is STILL PUBLISHED and how to suppress it. (A line that says there is no special does
      not count here: see EMPTY_RX under "Other rules".)
    - it is still linked elsewhere on the page: carried, reason outside_section, for as long as it stays linked,
      whatever no-special wording the section now shows; issue page:section_changed on every such run. A layout
      cut (an <hr>, a sub-heading or a bold label) can make the section end early or look empty while the real
      specials sit below it. A wrong withdrawal cannot be undone by the owner, while a wrong carry can (suppress
      file).
    - it is dated yesterday and linked nowhere: dropped.
    - it is gone from the page entirely: carried, reason withdrawal_pending, while it has been missing on fewer than
      withdraw_confirm_runs authoritative runs in a row; on that run it is withdrawn (not carried). Issue wd:<url>
      from the first missing run; after the withdrawal the same issue stays open while the date is today or later,
      the file is not listed again (listed as suppressed_by_owner counts as listed) and no other listed file covers
      that date. State withdrawn {url: {service_date, others, missing_runs}} keeps it open.
  A carried item is re-emitted in items / publish / publish_by_date from what earlier runs knew (link text, label,
  href, advisory links and the file metadata stored in state 'handoff'; fresher metadata from `files` wins; no
  metadata -> alert only), with the extra field carried = {"reason": ..., "missing_runs": n}. The page stays
  authoritative, so every other item (new ones too) is processed normally in the same run. A carried item dated
  yesterday is kept only for that service day's after-midnight trains.
  Missing-run counters (state withdraw_pending / outside_runs / listed_nolink_runs) reset whenever the URL is listed
  in the special section again, on any run; a run that is not understood keeps them unchanged and withdraws nothing.
  Any other previous item that is no longer listed is dropped (change withdrawn / replaced, info note).

Owner suppress file
-------------------
  cfg suppress_urls (patco_hourly.py --suppress-file), compared with norm_url. A suppressed URL is treated as not
  listed anywhere: never carried, never published, not fetched (candidate_urls; a suppressed regular-timetable link
  is not fetched either). A listed one stays in result['items'] with status suppressed_by_owner (info note), so the
  page still counts as understood. State owner_suppressed {url: date} keeps the tracked files the owner suppressed
  while the URL stays in suppress_urls and the date is yesterday or later: their dates stay understood, their
  nolink: notes are info and their entries count as in use. An entry that is not an absolute http(s) URL raises
  supbad:<sha>; an entry that matches no file listed, linked or tracked this run raises supnone:<norm_url> (info;
  an issue when it differs only in letter case from such a file, or while a file is carried this run). The
  suppress file takes effect on the first run that understands the page.

Other rules
-----------
  - Section layout: an <hr>, a non-special sub-heading or a heading-like bold label between a special heading and
    its FIRST item, inside the heading's container, is skipped when a dated link follows in that container (info
    cut:<n>); after the first item it ends the section.
  - Regular timetable: timetable_urls decides which timetable links are the regular timetable and which are
    specials that only mention "timetable" (a special named like the timetable raises ttname:<url>).
  - A dated line without a link that matches EMPTY_RX means no special for that date (info nospecial:); a tracked
    file of that date is withdrawn like a removed one. If that file is still linked elsewhere on the page it is
    carried outside_section instead, and the nospecial: note becomes an issue (STILL PUBLISHED, suppress file).
  - A published linked item (not a carried one) whose link text or line text matches EMPTY_RX stays published
    ("select trains cancelled" can describe a real special) and raises cxl:<url>, unless another date stands before
    the wording in the line text.
  - A PDF linked outside the special section(s) whose FILE NAME has a full date of today or later, that is not listed
    in the section in any form (norm_url), not a timetable link, not carried and not suppressed, raises
    outside:<url> and is not published.
  - A file handed off last run, dated today or later, that is still listed but no longer has a publishable status
    gives a change entry {change: unpublished, url, service_date, status}.

CLI (offline, for snapshots):
    python -I patco_discover.py <page.html> --page-url URL --fetched-at 2026-12-24T09:00-05:00
                                [--files files.json] [--prev prev_state.json] [--cfg cfg.json] [--out result.json]
"""
import datetime as dt
import hashlib
import json
import os
import re
import sys
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit, unquote
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import patco_dates as PD  # noqa: E402
# the date code lives in patco_dates; these names are also re-exported for code that imports them from here
from patco_dates import (MONTHS, MON_ABBR, WEEKDAYS, WD3, WD_RX, LONG_DATE_RX, NUM_DATE_RX,  # noqa: E402,F401
                         FILE_DATE_RXS, has_date_token, parse_text_date, filename_of, filename_date)

_choose_year = PD.choose_year

TZ = ZoneInfo("America/New_York")
VERSION = "discover-2"
HANDOFF_SCHEMA = "patco-discovery-handoff-1"

# a heading whose WHOLE text is "Special Schedule(s)" / "SPECIAL SCHEDULES:" / "Special Daily Schedules"
SPECIAL_HEADING_RX = re.compile(r"^\W*special\s+(?:daily\s+)?schedules?\s*(?:\(s\))?\W*$", re.I)
# wording that says there is no special schedule for a line's date: "None at this time", "normal schedule in effect",
# "no special schedule(s)", "regular schedule(s) (is/are) in effect", "cancelled"/"canceled", "postponed". Such a
# dated line without a link is not a dated item without a link (the page stays authoritative), and a tracked special
# for its date is withdrawn as usual (unless it is still linked elsewhere on the page). "postponed from" does not
# count: that line's date is the NEW date of a special moved there. "rescheduled" does not count either:
# "rescheduled from 12/20" names a special ON that line's date.
EMPTY_RX = re.compile(r"none at this time|normal schedule in effect|no special schedules?|"
                      r"regular\s+schedules?\s+(?:is\s+|are\s+)?in\s+effect|\bcancell?ed\b|"
                      r"\bpostponed\b(?!\s+from\b)", re.I)
REV_RX = re.compile(r"(?i)(?:[ _\-]*(?:rev(?:ision)?|ver|v)[ _\-]?(\d+)|[ _\-]revised|\s*\((\d+)\))$")
DIR_TEXT_RXS = [
    ("eastbound", re.compile(r"(?i)\beast\s*bound\b|\bEB\b")),
    ("westbound", re.compile(r"(?i)\bwest\s*bound\b|\bWB\b")),
]
REGULAR_TITLE_RX = re.compile(r"(?i)\b(monday\s+(?:through|thru|-)\s+friday|weekdays?)\b")
TIMETABLE_LINK_RX = re.compile(r"(?i)time\s*table")
EFFECTIVE_RX = re.compile(r"(?i)effective\s+(?:[a-z]+\.?,?\s+)?(\d{1,2}/\d{1,2}/\d{2,4})")
CONTAINERS = {"td", "th", "div", "section", "p", "li", "ul", "ol", "table", "tr", "article", "main", "center",
              "body", "form", "aside", "header", "footer", "nav"}
HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
EXT_KIND = {".pdf": "pdf", ".jpg": "image", ".jpeg": "image", ".png": "image", ".gif": "image",
            ".html": "html", ".htm": "html", ".asp": "html", ".aspx": "html", ".php": "html"}

# item statuses that reach the publish list, and those that may give trip updates
PUBLISHABLE = ("ok", "ok_no_title_date", "ok_title_disagrees", "unfetched", "not_pdf", "fetch_failed",
               "date_conflict_alert_only", "pdf_meta_failed")
PDF_OK = ("ok", "ok_no_title_date", "ok_title_disagrees")


# ----------------------------------------------------------------------------------------- URLs
_UNRESERVED = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"
_SUB_DELIMS = "!$&'()*+,;="
PATH_SAFE = frozenset(_UNRESERVED + _SUB_DELIMS + ":@/")
QUERY_SAFE = frozenset(PATH_SAFE | {"?"})
FRAG_SAFE = QUERY_SAFE
USERINFO_SAFE = frozenset(_UNRESERVED + _SUB_DELIMS + ":")
_HEXD = frozenset("0123456789abcdefABCDEF")
_URL_RX = re.compile(r"^(?:([A-Za-z][A-Za-z0-9+.\-]*):)?(//[^/?#]*)?([^?#]*)(\?[^#]*)?(#.*)?$", re.S)
_STRIP = "".join(chr(i) for i in range(0x21))          # C0 controls and space (WHATWG strips them at the ends)


def _pct(s, safe):
    """Percent-encode every character of s outside `safe` as UTF-8; keep valid %XX escapes as they are."""
    out, i, n = [], 0, len(s)
    while i < n:
        ch = s[i]
        if ch == "%" and i + 2 < n and s[i + 1] in _HEXD and s[i + 2] in _HEXD:
            out.append(s[i:i + 3])
            i += 3
            continue
        if ch in safe:
            out.append(ch)
        else:
            out.append("".join("%%%02X" % b for b in ch.encode("utf-8", "surrogatepass")))
        i += 1
    return "".join(out)


def _authority(a):
    """'//user@host:port' -> same, with a non-ASCII host IDNA-encoded (ASCII authorities are returned as is)."""
    body = a[2:]
    if body.isascii():
        return a
    userinfo, at, hostport = body.rpartition("@")
    m = re.match(r"^(.*?)(:\d*)?$", hostport, re.S)
    host, port = m.group(1), m.group(2) or ""
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError:
        host = _pct(host, frozenset(_UNRESERVED + _SUB_DELIMS))   # not a valid name: the fetch will fail cleanly
    return "//" + (_pct(userinfo, USERINFO_SAFE) + "@" if at else "") + host + port


def safe_url(u):
    """Request-safe form of a URL (see module docstring). Idempotent: safe_url(safe_url(u)) == safe_url(u)."""
    if not u:
        return u
    u = re.sub(r"[\t\n\r]", "", u).strip(_STRIP)
    scheme, auth, path, query, frag = _URL_RX.match(u).groups()
    out = (scheme + ":") if scheme is not None else ""
    if auth is not None:
        out += _authority(auth)
    out += _pct(path, PATH_SAFE)
    if query is not None:
        out += "?" + _pct(query[1:], QUERY_SAFE)
    if frag is not None:
        out += "#" + _pct(frag[1:], FRAG_SAFE)
    return out


url_key = safe_url      # the key for state items, file metadata, fail counters and known timetables

# characters an RFC 3986 authority may hold (userinfo, '@', reg-name / IPv4 / [IP-literal], ':', port, %XX). An href
# whose authority holds anything else (a raw space, '`', '{', '}', ...) is unusable.
AUTHORITY_SAFE = frozenset(_UNRESERVED + _SUB_DELIMS + ":@[]%")


def _split(u):
    """urlsplit that never raises: None for a URL it cannot split (an unbalanced '[' or ']' in the host makes urllib
    raise ValueError('Invalid IPv6 URL'))."""
    try:
        s = urlsplit(u)
        s.hostname          # these properties parse the authority too; .port is checked by the fetch layer
        return s
    except ValueError:
        return None


_PORT_RX = re.compile(r"[0-9]{1,5}", re.ASCII)


def port_ok(u):
    """True when the URL has no port, or a port of 1 to 5 ASCII digits in 1..65535 (Python's urlsplit().port also
    takes '+80', '1_0', '0' and an empty port; those are refused here). Never raises."""
    m = _URL_RX.match(u or "")
    a = m.group(2) if m else None
    if not a:
        return True
    hostport = a[2:].rpartition("@")[2]
    if hostport.startswith("["):
        end = hostport.find("]")
        rest = hostport[end + 1:] if end >= 0 else ""
    else:
        i = hostport.find(":")
        rest = hostport[i:] if i >= 0 else ""
    if not rest:
        return True
    if not rest.startswith(":"):
        return False
    port = rest[1:]
    return bool(_PORT_RX.fullmatch(port)) and 1 <= int(port) <= 65535


def resolve_href(base, href):
    """Resolve an href against the page URL as a browser does, then make it request-safe (safe_url).
    None when the href cannot be used as a URL: urllib cannot split it (unbalanced brackets in the host), its port is
    not a number in 1..65535 written with 1 to 5 ASCII digits (port_ok), or its authority holds characters outside
    RFC 3986's authority set. Callers treat None like a missing href (a dated item then counts as a dated line without
    a link: dated_item_without_link note)."""
    h = re.sub(r"[\t\n\r]", "", href or "").strip(_STRIP)
    m = re.match(r"^([A-Za-z][A-Za-z0-9+.\-]*):", h)
    bs = _split(base)
    scheme = (m.group(1) if m else (bs.scheme if bs else "")).lower()
    if scheme in ("http", "https"):
        pre = re.match(r"^[^?#]*", h).group(0)
        h = pre.replace("\\", "/") + h[len(pre):]
    try:
        u = safe_url(urljoin(base, h))
    except ValueError:
        return None
    s = _split(u)
    if s is None:
        return None
    try:
        s.port      # a non-numeric or out-of-range port is not a usable URL either
    except ValueError:
        return None
    if not port_ok(u):
        return None
    a = _URL_RX.match(u).group(2)
    if a is not None and not set(a[2:]) <= AUTHORITY_SAFE:
        return None
    return u


def norm_url(u):
    """Comparison key: scheme-less, lower-case host without www., percent-decoded path, encoded query.
    The raw and the percent-encoded form of a URL give the same key. Never raises: a URL urllib cannot split gets
    the key 'invalid:' + safe_url(u), equal only to itself."""
    if not u:
        return ""
    u = u.strip()
    if u.lower().startswith("hhttps://"):
        u = u[1:]
    su = safe_url(u if "://" in u else "https://" + u)
    s = _split(su)
    if s is None:
        return "invalid:" + su
    host = (s.hostname or "").lower()
    host = host[4:] if host.startswith("www.") else host
    return host + unquote(s.path).rstrip("/") + (("?" + s.query) if s.query else "")


def url_kind_hint(u):
    """'pdf' | 'image' | 'html' | 'other' from the path's extension; 'bad' for a URL urllib cannot split."""
    s = _split(u)
    if s is None:
        return "bad"
    ext = os.path.splitext(s.path)[1].lower()
    if not ext:
        return "html"
    return EXT_KIND.get(ext, "other")


def _keyed(d, merge=None):
    """Re-key a {url: value} mapping by url_key (deterministic: sorted, first wins unless merge is given)."""
    out = {}
    for k in sorted(d or {}):
        kk = url_key(k)
        if kk in out and merge:
            out[kk] = merge(out[kk], d[k])
        else:
            out.setdefault(kk, d[k])
    return out


# ----------------------------------------------------------------------------------------- HTML scan
class _MarkupError(ValueError):
    pass


class _Scanner(HTMLParser):
    """Flat event stream; tolerant of the page's mis-nesting (</H2></B>, unclosed <LI>, stray <UL>)."""

    def error(self, message):
        # Python 3.9 _markupbase calls error() on a malformed <![...]> or <!DOCTYPE ...> and expects it to raise
        raise _MarkupError(message)

    def parse_html_declaration(self, i):
        try:
            return super().parse_html_declaration(i)
        except (_MarkupError, AssertionError, UnboundLocalError, NotImplementedError):
            # treat a malformed declaration as a browser does: a bogus comment up to the next '>'
            j = self.rawdata.find(">", i + 2)
            return -1 if j < 0 else j + 1

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.ev = []
        self.stack = []          # open containers: [tag, id]
        self.nid = 0
        self.head = None         # capture for h1-h6
        self.bold = None         # capture for b/strong (outside headings and links)
        self.bold_depth = 0
        self.link = None
        self.in_nav = 0

    def _push(self, tag):
        self.nid += 1
        self.stack.append([tag, self.nid])
        return self.nid

    def _close_to(self, tag):
        if not any(t == tag for t, _ in self.stack):
            return
        while self.stack:
            t, i = self.stack.pop()
            self.ev.append({"k": "close", "tag": t, "cid": i})
            if t == tag:
                break

    def innermost(self):
        return self.stack[-1][1] if self.stack else 0

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in HEADINGS:
            self.head = {"k": "heading", "level": tag, "text": "", "cid": self.innermost(), "in_a": bool(self.link)}
            return
        if tag in ("b", "strong"):
            if self.head is None and self.link is None:
                if self.bold is None:
                    self.bold = {"k": "bold", "text": "", "cid": self.innermost()}
                self.bold_depth += 1
            return
        if tag == "a":
            self.link = {"k": "link", "href": a.get("href"), "text": "", "cid": self.innermost(),
                         "in_heading": self.head is not None}
            return
        if tag == "br":
            if self.head is not None:
                self.head["text"] += " "
            elif self.bold is not None:
                self.bold["text"] += " "
            elif self.link is not None:
                self.link["text"] += " "
            else:
                self.ev.append({"k": "br"})
            return
        if tag == "hr":
            self.ev.append({"k": "hr"})
            return
        if tag in ("li", "p"):
            # unclosed <LI>/<P>: a new one closes the previous sibling
            for t, _ in reversed(self.stack):
                if t in ("ul", "ol", "td", "div", "table", "section", "body"):
                    break
                if t == tag:
                    self._close_to(tag)
                    break
            cid = self._push(tag)
            self.ev.append({"k": "item_start", "tag": tag, "cid": cid})
            return
        if tag in CONTAINERS:
            self._push(tag)

    def handle_endtag(self, tag):
        if tag in HEADINGS and self.head is not None:
            h, self.head = self.head, None
            h["text"] = _norm(h["text"])
            self.ev.append(h)
            return
        if tag in ("b", "strong") and self.bold is not None:
            self.bold_depth -= 1
            if self.bold_depth <= 0:
                b, self.bold, self.bold_depth = self.bold, None, 0
                b["text"] = _norm(b["text"])
                if b["text"]:
                    self.ev.append(b)
            return
        if tag == "a" and self.link is not None:
            ln, self.link = self.link, None
            ln["text"] = _norm(ln["text"])
            self.ev.append(ln)
            return
        if tag in CONTAINERS:
            self._close_to(tag)

    def handle_data(self, data):
        if self.head is not None:
            self.head["text"] += data
        elif self.link is not None:
            self.link["text"] += data
        elif self.bold is not None:
            self.bold["text"] += data
        else:
            t = _norm(data)
            if t:
                self.ev.append({"k": "text", "text": t})

    def finish(self):
        self.close()
        for cap in (self.link, self.bold, self.head):
            if cap is not None:
                cap["text"] = _norm(cap["text"])
                self.ev.append(cap)
        while self.stack:
            t, i = self.stack.pop()
            self.ev.append({"k": "close", "tag": t, "cid": i})
        return self.ev


def _norm(s):
    return re.sub(r"\s+", " ", (s or "").replace("\xa0", " ")).strip()


def _dated_link_ahead(ev, start, cid):
    """True when, from ev[start] up to the close of container cid (exclusive), there is a link whose text carries a
    date or whose file name carries a full date, before another special heading."""
    for f in ev[start:]:
        if f["k"] == "close" and f["cid"] == cid:
            return False
        if f["k"] == "heading" and SPECIAL_HEADING_RX.match(f["text"] or ""):
            return False
        if f["k"] == "link" and f.get("href") and (has_date_token(f.get("text") or "") or
                                                   filename_date(f["href"]) is not None):
            return True
    return False


def _is_heading_like_bold(text):
    """A <b>/<strong> run that starts a new block (e.g. 'REGULAR SCHEDULE', 'Need assistance?') rather than an
    item label (which carries a date or weekday, e.g. 'Sunday, 10/28 | Eastbound ONLY')."""
    if has_date_token(text) or re.search(r"(?i)\b(mon|tue|wed|thu|fri|sat|sun)[a-z]*day\b", text):
        return False
    if re.search(r"(?i)modified|schedule in effect|until further notice|weekdays|weekends|service advisory", text):
        return False
    letters = re.sub(r"[^A-Za-z]", "", text)
    return bool(letters) and (letters.isupper() or text.rstrip().endswith(("?", ":")))


# ----------------------------------------------------------------------------------------- file names
def stem_and_rev(url):
    base = os.path.splitext(filename_of(url))[0]
    m = REV_RX.search(base)
    if not m:
        return base.lower(), 0
    n = m.group(1) or m.group(2)
    return base[:m.start()].lower(), int(n) if n else 1


def text_directions(*texts):
    out = set()
    for t in texts:
        for name, rx in DIR_TEXT_RXS:
            if t and rx.search(t):
                out.add(name)
    return sorted(out)


# ----------------------------------------------------------------------------------------- page structure
def scan_page(page_html, page_url):
    if isinstance(page_html, bytes):
        m = re.search(rb'charset=["\']?([A-Za-z0-9_\-]+)', page_html[:4000])
        enc = (m.group(1).decode() if m else "cp1252").lower()
        enc = "cp1252" if enc in ("iso-8859-1", "latin-1", "latin1") else enc
        try:
            page_html = page_html.decode(enc, errors="replace")
        except (LookupError, UnicodeError):   # a codec that is not a text codec or refuses errors="replace"
            page_html = page_html.decode("cp1252", errors="replace")
    sc = _Scanner()
    sc.feed(page_html)
    ev = sc.finish()

    sections, timetable, other = [], [], []
    i = 0
    while i < len(ev):
        e = ev[i]
        is_head = e["k"] == "heading" or (e["k"] == "bold")
        if is_head and SPECIAL_HEADING_RX.match(e["text"] or ""):
            sec = {"heading": e["text"], "heading_tag": e.get("level", "b/strong"), "items": [], "empty_marker": False,
                   "free_text": []}
            cid = e["cid"]
            cur = None
            j = i + 1
            nlinks = 0
            saw_empty_list = False
            while j < len(ev):
                f = ev[j]
                k = f["k"]
                fresh_item = cur is not None and not cur["texts"] and not cur["links"]
                cut = k == "hr" or (k == "heading" and not SPECIAL_HEADING_RX.match(f["text"] or "")) or (
                    k == "bold" and (cur is None or cur["kind"] == "line" or fresh_item)
                    and _is_heading_like_bold(f["text"]) and not SPECIAL_HEADING_RX.match(f["text"]))
                if cut:
                    # an <hr>, a sub-heading or a bold label between the heading and its FIRST item, still inside
                    # the heading's own container, is part of the heading block when a dated link follows in that
                    # container (_dated_link_ahead): skipped, not the section's end. The empty live layout (heading
                    # alone in its cell, the <hr> in the next row) still ends the section.
                    if cid != -1 and not nlinks and not any(it["texts"] or it["links"] for it in sec["items"]) \
                            and _dated_link_ahead(ev, j + 1, cid):
                        sec.setdefault("skipped_cuts", []).append(
                            "hr" if k == "hr" else "%s %r" % ("heading" if k == "heading" else "bold",
                                                              (f.get("text") or "")[:60]))
                        j += 1
                        continue
                    break
                if k == "close" and f["tag"] in ("ul", "ol") and cid != -1 and f["cid"] > e["cid"] and not nlinks \
                        and not any(it["texts"] or it["links"] for it in sec["items"]):
                    # a list opened after the heading, inside the heading's own container, closed with nothing in
                    # it: the list was emptied (read like "None at this time.")
                    saw_empty_list = True
                if k == "close" and f["cid"] == cid:
                    if nlinks or sec["items"]:
                        break
                    cid = -1    # heading sat alone in its cell (2015-18 layout): run on to the next heading/<hr>
                if k == "item_start":
                    cur = {"kind": f["tag"], "texts": [], "links": []}
                    sec["items"].append(cur)
                elif k == "link" and f.get("href") and url_kind_hint(f["href"]) == "pdf" and \
                        TIMETABLE_LINK_RX.search((f.get("text") or "") + " " + f["href"]) and \
                        not has_date_token(" ".join([f.get("text") or ""] + (cur["texts"] if cur else []))):
                    # an undated "PATCO Timetable" link inside the special block = the base timetable
                    timetable.append({"href": f["href"], "text": f["text"]})
                elif k == "link":
                    if cur is None or (cur["kind"] == "line" and cur["links"]):
                        cur = {"kind": "line", "texts": [], "links": []}
                        sec["items"].append(cur)
                    cur["links"].append({"href": f["href"], "text": f["text"]})
                    nlinks += 1
                    if EMPTY_RX.search(f["text"] or ""):
                        sec["empty_marker"] = True
                elif k in ("text", "bold"):
                    if EMPTY_RX.search(f["text"]):
                        sec["empty_marker"] = True
                    if cur is None:
                        cur = {"kind": "line", "texts": [], "links": []}
                        sec["items"].append(cur)
                    cur["texts"].append(f["text"])
                elif k == "br":
                    if cur is not None and cur["kind"] == "line" and cur["links"]:
                        cur = None
                j += 1
            sec["items"] = [it for it in sec["items"] if it["links"] or it["texts"]]
            if saw_empty_list and not sec["items"] and not sec["empty_marker"]:
                sec["empty_list"] = True
            sections.append(sec)
            i = j
            continue
        if e["k"] == "link" and e.get("href") and TIMETABLE_LINK_RX.search((e.get("text") or "") + " " + e["href"]) \
                and url_kind_hint(e["href"]) == "pdf":
            timetable.append({"href": e["href"], "text": e["text"]})
        if e["k"] == "link" and e.get("href"):
            # every link outside the special section(s), so that a listed special that the section scan no longer
            # reaches (a markup change cut the section short) is not mistaken for a withdrawal
            other.append({"href": e["href"], "text": e.get("text")})
        i += 1
    # base timetable "Effective 12/1/2025" text anywhere on the page
    txt = " ".join(x.get("text", "") for x in ev if x["k"] in ("text", "bold", "heading"))
    eff = sorted(set(EFFECTIVE_RX.findall(txt)))
    return {"sections": sections, "timetable_links": timetable, "effective": eff, "page_url": page_url,
            "other_links": other}


# ----------------------------------------------------------------------------------------- core
def _date_iso(d):
    return d.isoformat() if d else None


def _note(notes, code, severity, key, msg, **kw):
    n = {"code": code, "severity": severity, "key": key, "message": msg}
    n.update(kw)
    notes.append(n)


def classify_file(meta, cfg):
    """kind + regular-timetable check from fetched metadata (None if not fetched)."""
    if not meta:
        return None, False
    if meta.get("status") is not None and meta.get("status") >= 400:
        return "error", False
    if meta.get("error"):
        return "error", False
    kind = meta.get("kind")
    regular = False
    if kind == "pdf":
        shas = set(meta.get("page_text_sha") or [])
        reg = set(cfg.get("regular_page_text_sha") or [])
        if shas and reg and shas <= reg:
            regular = True
        title = meta.get("title") or ""
        if not regular and not has_date_token(title):
            tt = meta.get("title_text") or ""
            if REGULAR_TITLE_RX.search(title + " " + tt[:400]) and EFFECTIVE_RX.search(tt) and \
                    re.search(r"(?i)time\s*table", tt):
                regular = True
    return kind, regular


def _item_status(l, meta, D, regular):
    """Item status from the fetch outcome and the shared date decision D (precedence table in docs/DISCOVERY.md):
    regular timetable > undated > held conflict > fetch outcome (unfetched / fetch_failed / not_pdf /
    pdf_meta_failed: alert only, the title is unknown) > alert-only conflict > ok* (decided)."""
    if regular:
        return "skip_regular_timetable"
    if D["status"] == "undated":
        return "undated"
    if D["status"] == "conflict_hold":
        return "hold_date_conflict"
    if l["kind"] is None:
        return "unfetched"            # offline / dry run: no bytes
    if l["kind"] == "error":
        return "fetch_failed"
    if l["kind"] != "pdf":
        return "not_pdf"              # html/image/other: alert-only
    if meta.get("meta_error"):
        return "pdf_meta_failed"      # the PDF could not be read: alert only until a later run reads it
    if D["status"] == "conflict_alert_only":
        return "date_conflict_alert_only"
    if "pdf_title" in D["sources"]:
        return "ok" if "pdf_title" in D["basis"] else "ok_title_disagrees"
    return "ok_no_title_date"         # PDF without a dated title (parser must decide)


_DATE_STATUS_RANK = {s: i for i, s in enumerate(PD.STATUSES)}


def suppressed_norms(cfg):
    """cfg suppress_urls (the owner's list) as norm_url keys (http/https, www., %-encoding all match)."""
    out = set()
    for u in (cfg or {}).get("suppress_urls") or []:
        if isinstance(u, str) and u.strip():
            out.add(norm_url(u))
    return out


def _prev_today(prev, today):
    """Local date of the run that wrote the state's hand-off, never after today; today when unknown.
    That is state handoff_fetched_at (the last AUTHORITATIVE run, which built the hand-off; a run whose page is not
    understood keeps the hand-off and this time, but moves fetched_at on). An older state without it: its fetched_at."""
    try:
        d = dt.datetime.fromisoformat(prev.get("handoff_fetched_at") or prev.get("fetched_at")).astimezone(TZ).date()
    except (TypeError, ValueError, AttributeError):
        return today
    return min(d, today)


def tracked_items(prev_state, today, horizon_days=7, exclude=(), since=None):
    """The previous run's items that withdrawal protection (carry) applies to. Pure. Returns {url_key: record} (sorted
    keys): entries handed to the builder last run (state 'handoff'; an older state without one: its items) with a
    PUBLISHABLE status, a service date from `since` (default today) through the horizon, and a URL that is not a
    timetable link (exclude = this page's regular-timetable links, timetable_urls).
    The horizon is that of the run that built the hand-off (_prev_today: its date + horizon_days), also when runs whose
    page was not understood came in between: an item beyond it was not in the feed, so it is never carried into it.
    The state's known and base timetables are excluded only for a state without a hand-off: a hand-off entry is a
    published special, never a timetable. discover() passes since=yesterday, so that an outside_section /
    listed_without_link carry keeps yesterday's after-midnight trains."""
    prev = prev_state or {}
    excl = set(url_key(u) for u in exclude or ())
    if "handoff" not in prev:
        excl |= set(url_key(u) for u in prev.get("known_timetables") or [])
        excl |= set(url_key(u) for u in (prev.get("base_timetable") or {}).get("links") or [])
    lo = (since or today).isoformat()
    hi = (_prev_today(prev, today) + dt.timedelta(days=int(horizon_days))).isoformat()
    src = _keyed(prev["handoff"] if "handoff" in prev else (prev.get("items") or {}))
    out = {}
    for k in sorted(src):
        r = src[k] or {}
        sd = r.get("service_date")
        if sd and lo <= sd <= hi and r.get("status") in PUBLISHABLE and k not in excl:
            out[k] = r
    return out


def timetable_urls(page, page_url, prev_state=None):
    """The page's links to the REGULAR timetable, resolved and sorted: scan_page timetable_links (a PDF link whose
    text or URL says "timetable") minus the special schedules among them. A special is not skipped as the regular
    timetable, not dropped from tracking, and raises no base: issue.
    - A link whose file name does not say timetable (it matched by its link text or another part of its URL, e.g.
      "PATCO Timetable for New Year's Eve") is a special when the same file (norm_url) is listed in a dated
      special-section item, or was handed to the builder on the previous run with a publishable status (state
      'handoff'; older state: its publishable items).
    - A link whose FILE NAME says timetable (e.g. TimetableLCDs_Sunday_2026-12-27.pdf; a real precedent: 2022-08-13)
      is a special when the same file was handed off publishable on the previous run, or when all of these hold: it
      is listed in a dated special-section item whose text does not announce the regular schedule (_NORMAL_LINE_RX:
      the 2019-03-04 line "Normal Schedule in effect for Monday, March 4" links the regular
      PATCO_Timetable_2019-02-18.pdf, still the timetable), that line states the date in the file name (the regular
      PATCO_Timetable_2025-12-01.pdf on a line for 12/28 stays the timetable), and it is not a regular timetable the
      previous run saw (state known_timetables / base_timetable). discover() raises the issue ttname:<url> for such a
      file (timetable_named_specials)."""
    return _timetable_split(page, page_url, prev_state)[0]


def timetable_named_specials(page, page_url, prev_state=None):
    """{url: why} of the page's timetable links whose FILE NAME says timetable but that are kept as special schedules
    (timetable_urls). why: 'handed_off' and/or 'listed_dated'."""
    return _timetable_split(page, page_url, prev_state)[1]


# a dated special-section line that announces the regular schedule ("Normal Schedule in effect for Monday, March 4",
# "Normal weekday schedule", "regular Saturday schedule")
_NORMAL_LINE_RX = re.compile(r"(?i)\b(?:normal|regular)(?:\s+\w+){0,2}?\s+schedule")


def _line_matches_file_date(u, texts):
    """True when one of the special-section lines linking u states the date in u's file name
    (TimetableLCDs_Sunday_2026-12-27.pdf on "Sunday, December 27, 2026"; never the regular
    PATCO_Timetable_2025-12-01.pdf on a line for another date). Pure."""
    fd = filename_date(u)
    if fd is None:
        return False
    for t in texts:
        try:
            d, _info = parse_text_date(t, fd)
        except ValueError:
            continue
        if d == fd:
            return True
    return False


def _timetable_split(page, page_url, prev_state=None):
    sec_dated, sec_special, sec_texts = set(), set(), {}
    for s in page["sections"]:
        for it in s["items"]:
            txt = " ".join(it["texts"])
            for ln in it["links"]:
                h = (ln.get("href") or "").strip()
                u = resolve_href(page_url, h) if h else None
                both = ((ln.get("text") or "") + " " + txt).strip()
                if u and has_date_token(both):
                    sec_dated.add(norm_url(u))
                    if not _NORMAL_LINE_RX.search(both):
                        sec_special.add(norm_url(u))
                        sec_texts.setdefault(norm_url(u), []).append(both)
    prev = prev_state or {}
    src = _keyed(prev["handoff"] if "handoff" in prev else (prev.get("items") or {}))
    hand = {norm_url(k) for k, r in src.items() if (r or {}).get("status") in PUBLISHABLE}
    # the regular timetable(s) the previous run saw (a dated line "Normal weekday schedule" linking the regular
    # PATCO_Timetable_2025-12-01.pdf stays the timetable)
    known = {norm_url(u) for u in (prev.get("known_timetables") or []) +
             list((prev.get("base_timetable") or {}).get("links") or []) if isinstance(u, str)}
    special = sec_dated | hand
    out, named = set(), {}
    for x in page["timetable_links"]:
        u = resolve_href(page_url, x["href"])
        if u is None:
            continue
        n = norm_url(u)
        if TIMETABLE_LINK_RX.search(filename_of(u)):
            if n in hand or (n in sec_special and n not in known and _line_matches_file_date(u, sec_texts.get(n, ()))):
                named[u] = sorted(({"handed_off"} if n in hand else set()) |
                                  ({"listed_dated"} if n in sec_special else set()))
            else:
                out.add(u)
        elif n not in special:
            out.add(u)
    return sorted(out), {u: named[u] for u in sorted(named)}


_MONTH_NAMES = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
                "November", "December")
_DAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def _long_date(iso):
    """'2026-12-27' -> 'Sunday, December 27, 2026' (PATCO's link-text form; locale independent)."""
    d = dt.date.fromisoformat(iso)
    return "%s, %s %d, %d" % (_DAY_NAMES[d.weekday()], _MONTH_NAMES[d.month - 1], d.day, d.year)


def discover(page_html, page_url, fetched_at, files=None, prev_state=None, cfg=None):
    files = files or {}
    files_k = _keyed(files)
    cfg = dict(cfg or {})
    policy = cfg.get("date_conflict_policy", "alert_link_date")
    prev = prev_state or {}
    now = fetched_at.astimezone(TZ)
    today = now.date()
    yesterday = (today - dt.timedelta(days=1)).isoformat()
    notes = []
    page = scan_page(page_html, page_url)
    secs = page["sections"]

    # tt: only the links to the regular timetable (timetable_urls; a special whose link text says "timetable" is not
    # one); tt_named: specials whose file name says "timetable" (timetable_named_specials)
    tt, tt_named = _timetable_split(page, page_url, prev)
    base_links = set(tt)
    # tracked items (module docstring), computed before the item scan, which needs their advisory links: a dated line
    # whose only links are the advisory links of a tracked file of its date is a line without its schedule link
    horizon = int(cfg.get("horizon_days", 7))
    confirm_runs = int(cfg.get("withdraw_confirm_runs", 2))
    today_s = today.isoformat()
    # from yesterday: a tracked file of yesterday is carried only while it is still linked outside the section or
    # listed without a link (its after-midnight trains), never as withdrawal_pending
    tracked = tracked_items(prev, today, horizon, exclude=base_links, since=today - dt.timedelta(days=1))
    tracked_adv = {}
    for k_, r_ in tracked.items():
        for a_ in r_.get("advisory") or []:
            if isinstance(a_, dict) and a_.get("url"):
                tracked_adv.setdefault(r_["service_date"], set()).add(norm_url(a_["url"]))
    # ---------------- items -> candidate links
    cands, advisories, undated, pointers, nolink, nolink_empty = [], [], [], [], [], []
    for si, sec in enumerate(secs):
        for ii, it in enumerate(sec["items"]):
            label = " ".join(it["texts"])
            links = []
            for ln in it["links"]:
                href = (ln["href"] or "").strip()
                if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
                    continue
                url = resolve_href(page_url, href)
                if url is None:      # an href that is not a usable URL counts as no link
                    continue
                sch = urlsplit(url).scheme.lower()
                if sch not in ("http", "https"):
                    continue
                meta = files.get(url) or files_k.get(url)
                kind, regular = classify_file(meta, cfg)
                hint = url_kind_hint(url)
                links.append(dict(url=url, href=href, text=ln["text"], hint=hint, kind=kind, regular=regular,
                                  meta=meta or {}))
            # a link is a schedule candidate if it IS a pdf (fetched) or, unfetched, looks like a document
            primary = [l for l in links if (l["kind"] in ("pdf", "image", "error") if l["kind"] else
                                            l["hint"] in ("pdf", "image", "other"))]
            if not primary:
                html_links = [l for l in links if (l["kind"] or l["hint"]) == "html"]
                d_lbl, _ = parse_text_date(" ".join([label] + [l["text"] for l in links]), today)
                if html_links and d_lbl is None and not EMPTY_RX.search(label + " " + " ".join(l["text"] for l in html_links)):
                    pointers += [dict(url=l["url"], text=l["text"]) for l in html_links]
                elif html_links and d_lbl is not None and tracked_adv.get(d_lbl.isoformat()) and all(
                        norm_url(l["url"]) in tracked_adv[d_lbl.isoformat()] for l in html_links):
                    # the line of a tracked file whose schedule link was removed, with only the link(s) handed off
                    # WITH that file as its advisories left (real layout: "Sunday, August 23, 2026 | Service
                    # Advisory: <news page>"): a dated line without its schedule link (carried listed_without_link,
                    # nolink: issue), not a new alert-only document that "replaces" it
                    raw_txt = " ".join([label] + [ln.get("text") or "" for ln in it["links"]]).strip()
                    if EMPTY_RX.search(raw_txt):
                        nolink_empty.append(dict(text=raw_txt, date=d_lbl.isoformat()))
                    else:
                        nolink.append(dict(text=raw_txt, date=d_lbl.isoformat(),
                                           hrefs=[l["href"] for l in html_links], advisory_only=True))
                elif html_links and d_lbl is not None:
                    # dated item whose only link is a web page (news release, gview wrapper, ...)
                    primary = html_links
                elif label and not EMPTY_RX.search(label) and d_lbl is None:
                    undated.append(dict(text=label))
                elif not html_links:
                    # a dated item whose link is missing or unusable (no href, '#', javascript:, mailto:, a mistyped
                    # scheme) or that has no link at all: recorded (nolink / nolink_empty), not dropped silently
                    raw_txt = " ".join([label] + [ln.get("text") or "" for ln in it["links"]]).strip()
                    d_any, _ = parse_text_date(raw_txt, today)
                    if d_any is not None and not EMPTY_RX.search(raw_txt):
                        nolink.append(dict(text=raw_txt, date=d_any.isoformat(),
                                           hrefs=[(ln.get("href") or "") for ln in it["links"]]))
                    elif d_any is not None:
                        # "Sunday, 12/27 - trackwork cancelled, regular schedule in effect": no special schedule
                        # for that date (nospecial: note below)
                        nolink_empty.append(dict(text=raw_txt, date=d_any.isoformat()))
            for l in links:
                if l not in primary:
                    advisories.append(dict(item=(si, ii), url=l["url"], text=l["text"]))
            for l in primary:
                cands.append(dict(item=(si, ii), label=label, link=l,
                                  advisory=[dict(url=x["url"], text=x["text"]) for x in links if x not in primary]))

    # ---------------- per-candidate dates (shared rule, patco_dates) & status
    def make_item(c, notes):
        """One candidate (a link of a section item, or a carried item rebuilt from state) -> its item dict."""
        l = c["link"]
        meta = l["meta"]
        D = PD.decide_service_date(meta.get("title") if l["kind"] == "pdf" else None, l["text"], l["url"], today,
                                   item_text=c["label"], policy=policy)
        ds = D["sources"]
        L_src = D["page_text_source"] or "item_text"
        T_date, L_date, F_date = ds.get("pdf_title"), ds.get(L_src), ds.get("filename")
        L_info = D["found"].get(L_src) or {}
        for n in D["notes"]:
            if n["code"] == "link_weekday_mismatch":
                _note(notes, "link_weekday_mismatch", "info", "wd:%s" % l["url"],
                      "link/label text %r: weekday does not match its date" % L_info.get("text"), url=l["url"])
            elif n["code"] == "title_weekday_mismatch":
                _note(notes, "title_weekday_mismatch", "issue", "twd:%s:%s" % (l["url"], (meta.get("sha256") or "")[:12]),
                      "PDF title %r: weekday does not match the date in any nearby year" % meta["title"], url=l["url"])
        it = dict(url=l["url"], href=l["href"], link_text=l["text"], label=c["label"] or None,
                  host=(urlsplit(l["url"]).hostname or "").lower(), kind=l["kind"] or "unfetched:" + l["hint"],
                  sha256=meta.get("sha256"), bytes=meta.get("bytes"), http_status=meta.get("status"),
                  final_url=meta.get("final_url"), title=meta.get("title"),
                  local_path=meta.get("local_path"), stale=meta.get("stale"),
                  date_sources=dict(ds), date_decision=D,
                  advisory=c["advisory"], notes=[])
        if l["kind"] == "pdf" and meta.get("meta_error"):
            it["meta_error"] = meta["meta_error"]
        stem, rev = stem_and_rev(l["url"])
        it["stem"], it["rev"] = stem, rev
        # direction evidence
        it["direction_text"] = text_directions(c["label"], l["text"], filename_of(l["url"]).replace("_", " "))
        it["direction_tables"] = sorted(meta.get("directions") or []) or None
        it["direction_highlight"] = sorted(meta.get("highlight_directions") or []) or None
        # ---- service date + status
        is_base_link = l["url"] in base_links
        normal_text = bool(re.search(r"(?i)normal\s+schedule", c["label"] + " " + l["text"]))
        regular = l["regular"] or is_base_link or normal_text
        status = _item_status(l, meta, D, regular)
        sd = None
        if status == "skip_regular_timetable":
            sd = T_date or L_date or F_date
            it["regular_reason"] = ("pdf_content" if l["regular"] else "is_base_timetable_link" if is_base_link
                                    else "text_says_normal_schedule")
        elif status == "undated":
            if F_date:
                it["notes"].append("only the filename carries a date (%s)" % F_date)
        elif status != "hold_date_conflict":
            sd = D["service_date"]
        if status == "ok":
            if not L_date:
                it["notes"].append("only the PDF title carries a date")
            if (L_date and L_date != T_date) or (F_date and F_date != T_date):
                it["notes"].append("date sources disagree but the PDF title is backed by %s" %
                                   ("the filename" if F_date == T_date else "the link text"))
        elif status == "ok_title_disagrees":
            it["notes"].append("the PDF title says %s; the %s and the filename say %s" % (
                T_date, L_src.replace("_", " "), L_date))
        elif T_date is None and L_date and F_date and L_date != F_date and status not in (
                "undated", "skip_regular_timetable", "hold_date_conflict"):
            it["notes"].append("filename date %s != %s %s" % (F_date, L_src, L_date))
        it["service_date"] = sd
        it["status"] = status
        if L_date is None and status not in ("undated",):
            it["notes"].append("no date in link/item text")
        return it

    # owner override (cfg suppress_urls): a suppressed URL is treated as not listed anywhere
    sup = suppressed_norms(cfg)
    out_items, meta_of = [], {}
    for c in cands:
        if sup and norm_url(c["link"]["url"]) in sup:
            it = make_item(c, [])          # no date notes for a file the owner suppressed
            it["status"] = "suppressed_by_owner"
            it["suppressed"] = True
            out_items.append(it)
            continue
        it = make_item(c, notes)
        meta_of.setdefault(it["url"], c["link"]["meta"])
        out_items.append(it)
    page_items = [it for it in out_items if it["status"] != "suppressed_by_owner"]

    # ---------------- page-level status
    n_items = sum(len(s["items"]) for s in secs)
    # an emptied list (scan_page empty_list) reads like "None at this time."
    empty = any(s["empty_marker"] or s.get("empty_list") for s in secs) and not out_items
    # with cfg require_html_end (patco_hourly.py sets it, live and offline) a page whose end did not arrive (no </html>
    # in its last 4 KB) is not trusted. Every archived copy of the page, and the live page, has one.
    tail = (page_html or "")[-4096:]
    if isinstance(tail, bytes):
        tail = tail.decode("latin-1", "replace")
    # A dated line (yesterday or later) whose link is missing or unusable makes the page not understood
    # (dated_items_without_links: nothing is withdrawn and the previous feed stays live) only when NOTHING with a link
    # is listed and either its date has no TRACKED file (handed to the builder last run) and no tracked file the owner
    # suppressed, or an undated note or a pointer stands next to such lines (below). Otherwise the page stays
    # authoritative: such a line carries the tracked file of its date (carry reason listed_without_link, below) or,
    # for a date with nothing tracked, only raises its nolink: issue; when the section lists nothing else the page
    # status is ok_unlinked_only. This way the owner suppress file works and the other items are processed. The
    # nolink: issues below are raised either way.
    nolink_dates = sorted({u["date"] for u in nolink if u["date"] >= yesterday})
    covered = {it["service_date"] for it in page_items if it.get("service_date")}
    tracked_dates = {r_["service_date"] for r_ in tracked.values()}
    # a tracked file the owner suppressed is not in the next hand-off, so its date is no longer tracked; state
    # owner_suppressed ({url: date}, kept while the URL stays in the suppress file and the date is yesterday or later)
    # keeps such a date understood, so the page does not fall back to not understood after the owner acted
    osup_prev = {k: d for k, d in _keyed(prev.get("owner_suppressed") or {}).items()
                 if isinstance(d, str) and d >= yesterday and norm_url(k) in sup}
    osup_dates = set(osup_prev.values())
    lost_dates = [d for d in nolink_dates if d not in covered and not out_items and d not in tracked_dates and
                  d not in osup_dates]
    if nolink_dates and not out_items and not lost_dates and (undated or pointers):
        # an undated note or a pointer next to dated lines that lost their links ("Trains will operate on a modified
        # schedule. Check back later."): not understood
        lost_dates = list(nolink_dates)
    if cfg.get("require_html_end") and page_html and "</html>" not in tail.lower():
        page_status = "truncated"
    elif not secs:
        page_status = "no_special_heading"
    elif lost_dates:
        page_status = "dated_items_without_links"
    elif out_items or empty:
        page_status = "ok" if out_items else "ok_empty"
    elif nolink_dates:
        page_status = "ok_unlinked_only"     # every such line is for a tracked (or owner-suppressed) date
    elif pointers:
        page_status = "pointer_only"
    elif undated:
        page_status = "ok_undated_only"
    else:
        page_status = "heading_without_items"
    authoritative = page_status in ("ok", "ok_empty", "ok_undated_only", "ok_unlinked_only")

    # ---------------- tracked items missing from the special section(s): carry them (module docstring)
    # Only items handed to the builder last run, from yesterday through the previous run's horizon, never a timetable
    # link. A carry does not change the page status above. (horizon, confirm_runs and tracked are computed above,
    # before the item scan.)
    nolink_by_date = {}
    for u in nolink:
        if u["date"] >= yesterday:
            nolink_by_date.setdefault(u["date"], []).append(u)
    prev_hand = _keyed(prev.get("handoff") or {})
    pub_with = {}                    # date -> URLs handed to the builder for that date last run
    for k, r in prev_hand.items():
        pub_with.setdefault((r or {}).get("service_date"), set()).add(k)
    cur_keys = {it["url"] for it in page_items}
    listed_by_date = {}
    for it in page_items:
        if it.get("service_date"):
            listed_by_date.setdefault(it["service_date"], set()).add(it["url"])
    other_norm = {}
    for l in page.get("other_links") or []:
        u = resolve_href(page_url, l["href"])
        if u and norm_url(u) not in sup:
            other_norm.setdefault(norm_url(u), u)
    wd_prev = _keyed(prev.get("withdraw_pending") or {}, merge=max)
    out_prev = _keyed(prev.get("outside_runs") or {}, merge=max)
    nl_prev = _keyed(prev.get("listed_nolink_runs") or {}, merge=max)
    carry, confirmed, sup_dropped = [], [], []
    # A tracked file that the section no longer lists but the page still links elsewhere is ALWAYS carried
    # (outside_section), whatever the section says now ("None at this time.", a dated "... cancelled" line, "Normal
    # Schedule in Effect"). Any rule that withdraws it can be fooled by a layout cut (an <hr>, a sub-heading or a bold
    # label right after such a line, with the real specials below it), and a wrong withdrawal cannot be undone by the
    # owner, while a wrong carry can (suppress file). The owner is told: page:section_changed, and for a dated
    # no-special line a nospecial: ISSUE (below).
    no_special_dates = {u["date"] for u in nolink_empty}
    if authoritative:
        withdraw_pending, outside_runs, nolink_runs = {}, {}, {}
        for key, r in sorted(tracked.items()):
            sdp = r["service_date"]
            past = sdp < today_s       # yesterday
            if key in cur_keys:
                continue
            if sup and norm_url(key) in sup:
                if not past:
                    sup_dropped.append((key, sdp))
                continue
            if listed_by_date.get(sdp, set()) - pub_with.get(sdp, set()):
                continue        # another file is listed for that date: replaced (revision / rename)
            if sdp in nolink_by_date:
                # its date is still listed in the section, without a link ("(schedule coming soon)"): carried for
                # as long as that line stays (nolink: issue says so)
                nolink_runs[key] = nl_prev.get(key, 0) + 1
                carry.append((key, r, "listed_without_link", nolink_runs[key]))
                continue
            if norm_url(key) in other_norm:
                outside_runs[key] = out_prev.get(key, 0) + 1
                carry.append((key, r, "outside_section", outside_runs[key]))
                continue
            if past:
                continue        # yesterday's file no longer linked anywhere: dropped
            withdraw_pending[key] = wd_prev.get(key, 0) + 1
            if withdraw_pending[key] < confirm_runs:
                carry.append((key, r, "withdrawal_pending", withdraw_pending[key]))
            else:
                confirmed.append((key, sdp, withdraw_pending.pop(key)))
    else:
        # not understood: counts carried unchanged (not incremented), nothing withdrawn; a URL listed in the section
        # again resets its count on any run
        withdraw_pending = {k: v for k, v in wd_prev.items() if k not in cur_keys}
        outside_runs = {k: v for k, v in out_prev.items() if k not in cur_keys}
        nolink_runs = {k: v for k, v in nl_prev.items() if k not in cur_keys}
    owner_suppressed = {k: d for k, d in osup_prev.items() if k not in cur_keys}
    if authoritative:
        for key, sdp in sup_dropped:
            owner_suppressed[key] = sdp
    for key, r, reason, n in carry:
        rec = prev_hand.get(key)
        fm = files.get(key) or files_k.get(key)
        if rec is not None:
            meta = fm if fm is not None else (rec.get("meta") or {})
            c = dict(label=rec.get("label") or "", advisory=list(rec.get("advisory") or []),
                     link=dict(url=key, href=rec.get("href") or key, text=rec.get("link_text") or "",
                               hint=url_kind_hint(key), meta=meta))
        else:
            # an older state without a stored hand-off: the date from state, the file metadata from `files` when the
            # fetch layer has it, else no metadata (status unfetched -> alert only)
            meta = fm or {}
            c = dict(label="", advisory=[], link=dict(url=key, href=key, text=_long_date(r["service_date"]),
                                                      hint=url_kind_hint(key), meta=meta))
        c["link"]["kind"], c["link"]["regular"] = classify_file(meta, cfg)
        it = make_item(c, notes)
        if rec is None:
            it["link_text"] = None
            it["notes"].append("carried from a state without a stored hand-off: link text rebuilt from the stored "
                               "date %s" % r["service_date"])
        it["carried"] = {"reason": reason, "missing_runs": n}
        meta_of.setdefault(key, meta)
        out_items.append(it)

    moved = [(key, r["service_date"], n) for key, r, reason, n in carry if reason == "outside_section"]
    if moved:
        _note(notes, "special_section_changed", "issue", "page:section_changed",
              "%d file(s) published before are no longer inside the Special Schedule(s) section but are still linked "
              "elsewhere on the schedules page: %s. They are STILL PUBLISHED as on the previous run (the same alert, "
              "and the same trip updates where the feed had them; re-checked every run) until their date has "
              "passed: the page layout probably changed (an <hr>, a "
              "sub-heading or a bold label can cut the section scan short; check the page and scan_page in "
              "patco_discover.py). If PATCO moved a file out of the section on purpose (e.g. a cancelled special "
              "mentioned in a news note), stop publishing it by adding its URL to the owner suppress file "
              "(patco_hourly.py --suppress-file, a JSON list of URLs; patco/suppress_urls.json in the "
              "railme-realtime repo): it is dropped on the next run"
              % (len(moved), "; ".join("%s for %s (outside the section for %d run(s)%s)" % (
                  filename_of(k), d, n,
                  # an entry dated yesterday
                  "; its date has passed: kept only for that service day's after-midnight trains, dropped from the "
                  "next day on" if d < today_s else "") for k, d, n in moved)), urls=[k for k, _, _ in moved])
    for key, r, reason, n in carry:
        if reason != "withdrawal_pending":
            continue
        left = confirm_runs - n
        _note(notes, "withdrawn", "issue", "wd:%s" % key,
              "%s for %s is no longer linked anywhere on the schedules page (missing %d run(s) in a row). It is still "
              "published this run, as on the previous run (the same alert, and the same trip updates if the feed had "
              "them); it is removed if it is still missing on the next %s, and in any case once %s has passed. To "
              "remove it right away, add its URL to the owner suppress file (patco_hourly.py --suppress-file; "
              "patco/suppress_urls.json in the railme-realtime repo)"
              % (filename_of(key), r["service_date"], n, "run" if left == 1 else "%d runs" % left, r["service_date"]),
              url=key)
    for key, sdp in sup_dropped:
        _note(notes, "suppressed_by_owner", "info", "sup:%s" % key,
              "%s for %s: suppressed by the owner (suppress_urls): not published, not carried" % (filename_of(key), sdp),
              url=key)
    for it in out_items:
        if it["status"] == "suppressed_by_owner":
            _note(notes, "suppressed_by_owner", "info", "sup:%s" % it["url"],
                  "%s listed for %s: suppressed by the owner (suppress_urls): not published" % (
                      filename_of(it["url"]), it["service_date"]), url=it["url"])
    # feedback on the owner's suppress entries. An entry that is not an absolute http(s) URL matches nothing: issue.
    # An entry that matches no file listed, linked or tracked this run: info note, raised to an issue when it differs
    # from such a file only in letter case, or while a file is carried this run (the entry may have been meant for it).
    seen_norm = {}
    for u in ([c["link"]["url"] for c in cands] + [a["url"] for a in advisories] + list(tt) + list(tracked) +
              list(owner_suppressed) +    # an entry that keeps a suppressed date understood is in use
              [resolve_href(page_url, l["href"]) for l in page.get("other_links") or []]):
        if u:
            seen_norm.setdefault(norm_url(u), u)
    for e in sorted(set(x.strip() for x in (cfg.get("suppress_urls") or []) if isinstance(x, str) and x.strip())):
        n_ = norm_url(e)
        if n_ in seen_norm:
            continue            # matches (norm_url: http/https, www., %-encoding; also a URL without its scheme)
        try:
            sp_ = urlsplit(e)
            ok_abs = sp_.scheme.lower() in ("http", "https") and bool(sp_.hostname)
        except ValueError:
            ok_abs = False
        if not ok_abs:
            # surrogatepass: an entry with a lone surrogate (valid JSON) must not crash the key
            _note(notes, "suppress_entry_invalid", "issue", "supbad:%s" % hashlib.sha256(
                e.encode("utf-8", "surrogatepass")).hexdigest()[:12],
                  "owner suppress file entry %r is not an absolute http(s) URL, so it suppresses nothing; write the "
                  "URL in full as it is linked on the schedules page, e.g. "
                  "https://www.ridepatco.org/schedules/TW_2026-12-27.pdf" % e[:200])
            continue
        ci = sorted(u for k_, u in seen_norm.items() if k_.lower() == n_.lower())
        live_carry = sorted(k for k, _r, _why, _n in carry)
        _note(notes, "suppress_entry_unmatched", "issue" if ci or live_carry else "info", "supnone:%s" % n_,
              "owner suppress file entry %s matches no file listed, linked or tracked on the schedules page this run, "
              "so it suppresses nothing%s%s; remove it from the suppress file once it is no longer needed" % (
                  e[:200], " (it differs only in upper/lower case from %s: the path part of a URL is case-"
                           "sensitive)" % ", ".join(ci) if ci else "",
                  "; %d file(s) are still published by carry this run (%s): if the entry was meant for one of them, "
                  "correct it" % (len(live_carry), ", ".join(filename_of(k) for k in live_carry)) if live_carry
                  else ""), url=e)

    # ---------------- group by date: revisions, direction splits, multiple documents (carried items included)
    by_date = {}
    for it in out_items:
        if it["service_date"] and it["status"] not in ("skip_regular_timetable", "hold_date_conflict", "undated",
                                                       "suppressed_by_owner"):
            by_date.setdefault(it["service_date"], []).append(it)
    groups = []
    for d in sorted(by_date):
        its = sorted(by_date[d], key=lambda x: (x["stem"], -x["rev"], x["url"]))
        live, same_url = [], []
        seen_stem, seen_url = {}, {}
        for it in its:
            if it["url"] in seen_url:
                # the same URL listed twice (e.g. its raw and its %-encoded form): one document
                it["status_group"] = "duplicate_url"
                it["duplicate_of"] = it["url"]
                same_url.append(it)
                continue
            seen_url[it["url"]] = it
            if it["stem"] in seen_stem:
                it["status_group"] = "superseded"
                it["superseded_by"] = seen_stem[it["stem"]]["url"]
                continue
            seen_stem[it["stem"]] = it
            live.append(it)
        # identical bytes listed twice for one date -> one document
        uniq, by_sha = [], {}
        for it in live:
            if it["sha256"] and it["sha256"] in by_sha:
                it["status_group"] = "duplicate_bytes"
                it["duplicate_of"] = by_sha[it["sha256"]]["url"]
                continue
            if it["sha256"]:
                by_sha[it["sha256"]] = it
            uniq.append(it)
        g = {"service_date": d, "urls": [x["url"] for x in uniq],
             "superseded": [x["url"] for x in its if x not in uniq and x not in same_url]}
        sup_ = [x for x in its if x.get("status_group") == "superseded"]
        g["revisions"] = [dict(url=x["url"], rev=x["rev"], superseded_by=x["superseded_by"]) for x in sup_]
        chosen = sorted(set(x["superseded_by"] for x in sup_))
        g["revision_chosen"] = [dict(url=u, stem=seen_url[u]["stem"], rev=seen_url[u]["rev"]) for u in chosen]
        g["duplicates"] = sorted(
            [dict(url=x["url"], duplicate_of=x["duplicate_of"], why="same_bytes") for x in its
             if x.get("status_group") == "duplicate_bytes"] +
            [dict(url=x["url"], duplicate_of=x["duplicate_of"], why="same_url") for x in same_url],
            key=lambda z: (z["url"], z["why"]))
        if len(uniq) == 1:
            g["status"] = "single"
            uniq[0]["status_group"] = "use"
            uniq[0]["directions"] = uniq[0]["direction_tables"] or uniq[0]["direction_text"] or None
        else:
            tabs = [set(x["direction_tables"] or []) for x in uniq]
            if all(len(t) == 1 for t in tabs) and len(set().union(*tabs)) == len(uniq):
                g["status"] = "split_by_direction"
                for x in uniq:
                    x["status_group"] = "use"
                    x["directions"] = x["direction_tables"]
            else:
                g["status"] = "multiple_documents"
                for x in uniq:
                    x["status_group"] = "use_alert_only"
                    x["directions"] = x["direction_tables"] or x["direction_text"] or None
                if d >= today.isoformat():
                    bad = [x for x in uniq if x["status"] in ("fetch_failed", "pdf_meta_failed")]
                    _note(notes, "multiple_documents", "issue", "multi:%s:%s" % (d, "|".join(sorted(
                        (x["sha256"] or x["url"])[:16] for x in uniq))),
                          "%d different documents listed for %s: publishing one whole-day alert; please check" %
                          (len(uniq), d) + (
                              # say when the cause may be a file that could not be fetched / read
                              "; %d of them could not be %s (%s), so their directions are unknown: this may be a "
                              "direction split whose other file failed" % (
                                  len(bad), "fetched or read", ", ".join("%s %s" % (filename_of(x["url"]), x["status"])
                                                                          for x in bad)) if bad else ""),
                          urls=[x["url"] for x in uniq])
        g["directions"] = {x["url"]: x.get("directions") for x in uniq}
        if g["superseded"]:
            _note(notes, "revision_superseded", "info", "rev:%s" % d,
                  "older file(s) for %s listed next to a revision; using the highest revision" % d,
                  urls=g["superseded"])
        groups.append(g)

    # a PDF linked OUTSIDE the special section(s) whose file name carries a full date of today or later is not
    # published (the scan cannot tell what it is for) but raises an issue: it is how a new special placed after a
    # markup change that cut the section short shows up. Skipped: a URL listed in the section in any form (norm_url:
    # http/https, www., %-encoding), timetable links, carried and suppressed URLs, and dates from link text only or
    # without a year. It raises no false alarm on any archived copy of the page.
    sec_norms = set()
    for sec in secs:
        for it_ in sec["items"]:
            for ln in it_["links"]:
                u = resolve_href(page_url, (ln.get("href") or "").strip()) if ln.get("href") else None
                if u:
                    sec_norms.add(norm_url(u))
    skip_norms = sec_norms | {norm_url(u) for u in base_links} | {norm_url(k) for k, _, _, _ in carry} | sup
    outside = []
    for l in page.get("other_links") or []:
        u = resolve_href(page_url, l["href"])
        if not u or url_kind_hint(u) != "pdf" or norm_url(u) in skip_norms or \
                TIMETABLE_LINK_RX.search((l.get("text") or "") + " " + u):
            continue
        d_o = filename_date(u)
        if d_o and d_o >= today and u not in {x[0] for x in outside}:
            outside.append((u, d_o.isoformat(), l.get("text")))
    for u, d_o, txt in outside:
        _note(notes, "special_link_outside_section", "issue", "outside:%s" % u,
              "%s (file name dated %s, link text %r) is linked on the schedules page outside the Special Schedule(s) "
              "section: %s. If it is a special schedule, the page layout probably changed; check scan_page"
              % (filename_of(u), d_o, (txt or "")[:120],
                 # on a page that is not understood nothing is withdrawn either
                 "not published" if authoritative else
                 "not newly published; this run the schedules page is not understood (%s), so the published feed is "
                 "left exactly as it was (a file that was in it before, this one included, stays in it)" % page_status),
              url=u)

    for u in undated:
        _note(notes, "undated_item", "issue", "undated:%s" % hashlib.sha256(
            u["text"].encode("utf-8", "surrogatepass")).hexdigest()[:12],
              "special-schedule item without a date: %r" % u["text"][:160])
    nl_carried = {}
    for key, r, reason, n in carry:
        if reason == "listed_without_link":
            nl_carried.setdefault(r["service_date"], []).append(key)
    for u in nolink:
        if u["date"] >= yesterday:
            kc = sorted(nl_carried.get(u["date"]) or [])
            ks = [] if kc else sorted(k for k, d in owner_suppressed.items() if d == u["date"])
            if ks:
                # the owner suppressed the file of that date: nothing left to do (info)
                _note(notes, "dated_item_without_link", "info",
                      "nolink:%s" % hashlib.sha256(u["text"].encode("utf-8", "surrogatepass")).hexdigest()[:12],
                      "special-schedule item for %s has no usable link (href %s): the file published for that date "
                      "before (%s) is suppressed by the owner (suppress_urls): not published, not carried: %r" % (
                          u["date"], [h[:80] for h in u["hrefs"]] or "none", ", ".join(filename_of(k) for k in ks),
                          u["text"][:160]), urls=ks)
                continue
            _note(notes, "dated_item_without_link", "issue",
                  "nolink:%s" % hashlib.sha256(u["text"].encode("utf-8", "surrogatepass")).hexdigest()[:12],
                  "special-schedule item for %s has no usable link (href %s): %s: %r" % (
                      u["date"], [h[:80] for h in u["hrefs"]] or "none",
                      # a tracked file of that date is carried (listed_without_link)
                      ("the file published for that date before (%s) is STILL PUBLISHED as on the previous run (the "
                       "same alert, and the same trip updates if the feed had them) for as long as this line is "
                       "listed, until the date has passed%s. If PATCO cancelled that special, add its URL to the owner "
                       "suppress file (patco_hourly.py --suppress-file; patco/suppress_urls.json in the "
                       "railme-realtime repo) to stop publishing it" % (
                           ", ".join(filename_of(k) for k in kc),
                           # an entry dated yesterday
                           " (that date has passed: kept only for its after-midnight trains, dropped from the next "
                           "day on)" if u["date"] < today_s else "")) if kc else
                      "nothing new is published for it" if authoritative else
                      # page not understood: name the way out
                      "the schedules page is not understood (no file was published for that date before and nothing "
                      "else is listed), so the published feed is left exactly as it was, with every alert and trip "
                      "update it already has, until the page is understood again; the owner suppress file "
                      "(patco_hourly.py --suppress-file) takes effect on the first run that understands the page. If "
                      "PATCO lists a schedule for that date, link it (or wait for PATCO to)", u["text"][:160]) +
                  (" (the line's only link(s) are the advisory link(s) published with that file before: %s)"
                   % ", ".join(h[:120] for h in u["hrefs"]) if u.get("advisory_only") else ""),
                  **({"urls": kc} if kc else {}))
    out_carried = {}
    for key, r, reason, n in carry:
        if reason == "outside_section":
            out_carried.setdefault(r["service_date"], []).append(key)
    for u in nolink_empty:   # dated lines that say there is no special for their date
        if u["date"] >= yesterday and out_carried.get(u["date"]):
            # the section says there is no special for that date, but the file published for it before is still
            # linked elsewhere on the page: carried, and the owner decides
            kc = sorted(out_carried[u["date"]])
            _note(notes, "dated_item_no_special", "issue",
                  "nospecial:%s" % hashlib.sha256(u["text"].encode("utf-8", "surrogatepass")).hexdigest()[:12],
                  "special-schedule line for %s says %r, but the file published for that date before (%s) is still "
                  "linked elsewhere on the schedules page, so it is STILL PUBLISHED (the same alert, and the same "
                  "trip updates if the feed had them) %s. If PATCO cancelled that special, add "
                  "its URL to the owner suppress file (patco_hourly.py --suppress-file; "
                  "patco/suppress_urls.json in the railme-realtime repo) to stop publishing it"
                  % (u["date"], u["text"][:160], ", ".join(filename_of(k) for k in kc),
                     "only for that service day's after-midnight trains (its date has passed; dropped from the next "
                     "day on)" if u["date"] < today_s else "until its date has passed"), urls=kc)
        elif u["date"] >= yesterday:
            _note(notes, "dated_item_no_special", "info",
                  "nospecial:%s" % hashlib.sha256(u["text"].encode("utf-8", "surrogatepass")).hexdigest()[:12],
                  "special-schedule line for %s says there is no special schedule (%r): nothing is published for "
                  "that date; a special published for it before that is no longer linked anywhere on the page is "
                  "%s" % (u["date"], u["text"][:160], "dropped (its date has passed)" if u["date"] < today_s else
                          "withdrawn like a removed one (wd: issue)"))
    for si, sec in enumerate(secs):   # layout cuts that scan_page skipped
        if sec.get("skipped_cuts"):
            _note(notes, "section_layout_cut_skipped", "info", "cut:%d" % si,
                  "special section %r: %s between the heading and its first item read as part of the heading (the "
                  "items after it are in the section)" % (sec["heading"][:60], ", ".join(sec["skipped_cuts"])))
    for it in out_items:
        if it["status"] == "suppressed_by_owner":
            continue
        if it["status"] == "undated":
            _note(notes, "undated_item", "issue", "undated:%s" % it["url"],
                  "special-schedule link without any date (link text, item text, filename, PDF title): %s %r"
                  % (it["url"], (it["label"] or it["link_text"] or "")[:160]), url=it["url"])
        if it["status"] in ("hold_date_conflict", "date_conflict_alert_only"):
            ds = it["date_sources"]
            if max(ds.values()) >= yesterday:
                _note(notes, "date_conflict", "issue", "date:%s:%s" % (it["url"], (it["sha256"] or "")[:12]),
                      "dates disagree for %s: %s (%s)" % (
                          filename_of(it["url"]), ds, "nothing published for it" if it["status"] == "hold_date_conflict"
                          else "alert only, on the link-text date %s; no trip changes" % it["service_date"]),
                      url=it["url"])
        if it["status"] == "ok_title_disagrees" and it["service_date"] >= yesterday:
            _note(notes, "title_date_differs", "issue", "tdd:%s:%s" % (it["url"], (it["sha256"] or "")[:12]),
                  "%s: %s; publishing %s (two sources agree)" % (filename_of(it["url"]), it["notes"][0],
                                                                 it["service_date"]), url=it["url"])
        if it["status"] == "not_pdf" and it["service_date"] and it["service_date"] >= today.isoformat():
            _note(notes, "not_pdf", "issue", "notpdf:%s" % it["url"],
                  "%s is listed for %s but is not a PDF (%s): alert only" % (it["url"], it["service_date"], it["kind"]),
                  url=it["url"])
        if it["status"] == "skip_regular_timetable":
            _note(notes, "regular_timetable_listed", "info", "reg:%s" % it["url"],
                  "%s listed for %s is the regular timetable: skipped" % (filename_of(it["url"]), it["service_date"]),
                  url=it["url"])
        if it["service_date"] and it["date_sources"] and it["status"] == "ok" and it["notes"]:
            _note(notes, "date_minor_disagreement", "info", "dm:%s" % it["url"], "; ".join(it["notes"]), url=it["url"])
        dt_txt, dt_tab = set(it["direction_text"]), set(it["direction_tables"] or [])
        if dt_tab and dt_txt and not dt_txt <= dt_tab:
            _note(notes, "direction_disagreement", "info", "dir:%s" % it["url"],
                  "text says %s, PDF tables are %s" % (sorted(dt_txt), sorted(dt_tab)), url=it["url"])

    # a file whose NAME says timetable, linked where the page's timetable links are read (outside the section), that
    # is listed dated in the section or was published as a special last run: kept as a special (not skipped, still
    # tracked), with one informative issue
    for u, why in sorted(tt_named.items()):
        if sup and norm_url(u) in sup:
            continue
        _note(notes, "special_named_timetable", "issue", "ttname:%s" % u,
              "%s is named like the regular timetable and linked on the schedules page where timetable links are read, "
              "but it %s: it is treated as a SPECIAL schedule (published for its date, not skipped as the regular "
              "timetable, no base: issue). If it really is the new regular timetable, add its URL to the owner "
              "suppress file (patco_hourly.py --suppress-file) and update RailMe static"
              % (filename_of(u), " and ".join({"handed_off": "was published as a special on the previous run",
                                               "listed_dated": "is listed with a date in the Special Schedule(s) "
                                                               "section"}[w] for w in why)), url=u)

    # ---------------- compare with previous run (keys through url_key: raw and encoded forms match)
    pst = _keyed(prev.get("items") or {})
    known_hosts = set(prev.get("known_hosts") or cfg.get("known_hosts") or [])
    state_items = {}
    fail_runs = _keyed(prev.get("fetch_fail_runs") or {}, merge=max)
    changes = []
    withdrawn_open = {}
    if authoritative:
        for it in out_items:
            if it["status"] == "suppressed_by_owner":
                continue              # not listed, as far as the state is concerned
            key = it["url"]
            p = pst.get(key)
            if p is None:
                ch = "new"
            elif it["sha256"] and p.get("sha256") and it["sha256"] != p.get("sha256"):
                ch = "content_changed"
            else:
                ch = "unchanged"
            it["change"] = ch
            if ch != "unchanged":
                changes.append(dict(change=ch, url=key, service_date=it["service_date"]))
            ph = prev_hand.get(key) or {}
            if ph and it["status"] not in PUBLISHABLE and (ph.get("service_date") or "") >= today_s:
                # a file handed off last run that is still listed but no longer published (its status is not
                # publishable now: undated, held date conflict, regular timetable, ...)
                changes.append(dict(change="unpublished", url=key, service_date=ph.get("service_date"),
                                    status=it["status"]))
            if it["status"] in ("fetch_failed", "pdf_meta_failed"):
                fail_runs[key] = fail_runs.get(key, 0) + 1
                if fail_runs[key] >= cfg.get("fetch_fail_runs_before_issue", 2) and it["service_date"] and \
                        it["service_date"] >= today.isoformat():
                    if it["status"] == "fetch_failed":
                        _note(notes, "fetch_failed", "issue", "fetch:%s" % key, "%s failed %d runs in a row (%s)" % (
                            key, fail_runs[key], it.get("http_status")), url=key)
                    else:
                        _note(notes, "pdf_meta_failed", "issue", "meta:%s" % key,
                              "%s: the PDF could not be read %d runs in a row (%s): alert only" % (
                                  key, fail_runs[key], (it.get("meta_error") or "")[:200]), url=key)
            else:
                fail_runs.pop(key, None)
            state_items[key] = {k: it.get(k) for k in ("service_date", "sha256", "status", "host", "stem", "rev")}
            state_items[key]["first_seen"] = (p or {}).get("first_seen") or now.isoformat()
            # a date that used to have another URL: replaced (revision or rename)
        cur_urls = set(state_items)
        confirmed_by = {k: (sdp, n) for k, sdp, n in confirmed}
        for key, p in sorted(pst.items()):
            if key in cur_urls:
                continue
            sdp = p.get("service_date")
            if sdp and sdp >= today.isoformat():
                repl = sorted(u for u, s in state_items.items() if s.get("service_date") == sdp)
                if sup and norm_url(key) in sup:
                    changes.append(dict(change="suppressed", url=key, service_date=sdp, by=repl))
                    continue
                if key in confirmed_by:
                    changes.append(dict(change="withdrawn", url=key, service_date=sdp, by=repl))
                    continue
                ch = "replaced" if repl else "withdrawn"
                changes.append(dict(change=ch, url=key, service_date=sdp, by=repl))
                if ch == "withdrawn":
                    # not a tracked item (never handed to the builder, beyond the horizon, a timetable link): dropped,
                    # info only: no carry, no issue, no waiting runs
                    _note(notes, "withdrawn", "info", "wd:%s" % key,
                          "%s for %s is no longer listed: %s" % (
                              filename_of(key), sdp, "stop publishing it" if key in prev_hand and sdp <= (
                                  _prev_today(prev, today) + dt.timedelta(days=horizon)).isoformat() else
                              "dropped (it was beyond the %d-day horizon, so not in the feed)" % horizon
                              if key in prev_hand else "dropped (it was not published: status %s)" % p.get("status")),
                          url=key)
        # a confirmed withdrawal is an issue (same key wd:<url> as its waiting runs: one GitHub issue) that stays open
        # while its date is today or later, it is not listed again and no other listed file covers that date
        for key, sdp, n in confirmed:
            withdrawn_open[key] = {"service_date": sdp, "others": sorted(pub_with.get(sdp, set()) - {key}),
                                   "missing_runs": n}
        # listed again counts also when the owner suppresses it (sup: info note)
        sup_listed = {norm_url(it["url"]) for it in out_items if it["status"] == "suppressed_by_owner"}
        for key, w in sorted(_keyed(prev.get("withdrawn") or {}).items()):
            w = {"service_date": w, "others": []} if isinstance(w, str) else dict(w or {})
            sdw = w.get("service_date")
            if key in cur_keys or norm_url(key) in sup_listed or not sdw or sdw < today.isoformat() or \
                    listed_by_date.get(sdw, set()) - set(w.get("others") or []):
                continue
            withdrawn_open.setdefault(key, w)
        for key, w in sorted(withdrawn_open.items()):
            _note(notes, "withdrawn", "issue", "wd:%s" % key,
                  "%s for %s is no longer listed on the schedules page%s: its alert and trip updates were removed from "
                  "the feed. This issue closes by itself when the file is listed again, another file is listed for "
                  "that date, or the date has passed" % (
                      filename_of(key), w["service_date"],
                      " (missing %d runs in a row)" % w["missing_runs"] if w.get("missing_runs") else ""), url=key)
        unrec = 0
    else:
        # keep last known items; do not withdraw anything on an unrecognised page
        state_items = dict(pst)
        withdrawn_open = dict(_keyed(prev.get("withdrawn") or {}))
        unrec = int(prev.get("unrecognized_runs") or 0) + 1
        # raised on the FIRST such run when the page arrived whole (not truncated, not an empty fetch) and the frozen
        # feed still holds a special published before for today or later (a page PATCO edited into a state the scan
        # does not understand freezes those alerts and trip updates); otherwise after unrecognized_runs_before_issue
        # runs (default 3), since it may be a transient glitch
        frozen = sorted(k for k, r_ in tracked.items() if r_["service_date"] >= today_s)
        # whole: the page arrived (not truncated, not an empty fetch) AND its special section was found (a page without
        # the heading keeps the unrecognized_runs_before_issue rule)
        whole = bool(page_html) and page_status != "truncated" and bool(secs)
        if unrec >= cfg.get("unrecognized_runs_before_issue", 3) or (frozen and whole):
            # ONE key for every not-understood status, so one outage is one issue (the status, which may change from
            # run to run during an outage, is in the message)
            _note(notes, "page_unrecognized", "issue", "page:not_authoritative",
                  "schedules page not understood for %d run(s) (page status this run: %s); previous items kept, nothing "
                  "withdrawn, the published feed is left as it was%s" % (
                      unrec, page_status,
                      "; it still holds %d special(s) published before (%s): they stay published until the page is "
                      "understood again (the owner suppress file, patco_hourly.py --suppress-file, takes effect on the "
                      "first run that understands the page)" % (
                          len(frozen), ", ".join("%s for %s" % (filename_of(k), tracked[k]["service_date"])
                                                 for k in frozen)) if frozen else ""),
                  page_status=page_status)
    seed_hosts = set(h.lower() for h in cfg.get("known_hosts") or [])
    for it in out_items:
        if it["status"] == "suppressed_by_owner":
            continue
        h = it["host"]
        if h and h not in known_hosts and authoritative:
            _note(notes, "new_host", "issue", "host:%s" % h,
                  "PATCO linked a special schedule on a host not seen before: %s (%s)" % (h, it["url"]),
                  url=it["url"], held=bool(cfg.get("hold_new_hosts")))
            if cfg.get("hold_new_hosts"):
                it["status"] = "hold_new_host"
        elif h and authoritative and cfg.get("sticky_new_hosts") and h not in seed_hosts:
            # still not in the configured list: keep the issue open (not one-shot)
            _note(notes, "new_host", "issue", "host:%s" % h,
                  "PATCO links a special schedule on a host that is not in the configured known-hosts list: %s (%s); "
                  "add it to the list once checked" % (h, it["url"]), url=it["url"], held=False)
    if authoritative:
        known_hosts |= set(it["host"] for it in out_items if it["host"] and it["status"] != "suppressed_by_owner")

    # ---------------- base timetable (issue when a timetable URL never seen before appears, or with cfg static_folder
    # while the page's timetable is newer than the RailMe folder)
    base = {"links": tt, "effective": page["effective"]}   # tt: timetable_urls
    pbase = prev.get("base_timetable")
    if pbase and pbase.get("links"):
        pbase = dict(pbase, links=sorted(set(url_key(u) for u in pbase["links"])))
    known_tt = set(url_key(u) for u in (prev.get("known_timetables") or cfg.get("known_timetables") or []))
    first_run = not prev
    new_tt = [u for u in tt if u not in known_tt]
    fdate = _folder_date(cfg.get("static_folder"))
    if fdate is not None:
        # compare dates, not "URL never seen": raised on every run while the page's timetable is newer than the
        # RailMe folder in use; a new timetable that names no date keeps the first-sight rule (below)
        eff = max((d for d in (_slash_date(x) for x in base["effective"]) if d), default=None)
        tdate = {u: filename_date(u) or eff for u in tt}
        pending = [u for u in tt if tdate[u] is not None and tdate[u] > fdate]
        if pending:
            _note(notes, "base_timetable_changed", "issue", "base:%s" % "|".join(pending),
                  "regular timetable %s (effective %s) is newer than the RailMe static folder in use (%s); update "
                  "RailMe static (feedData prodCsvFolder) before trusting diffs" % (
                      pending, base["effective"], cfg.get("static_folder")), urls=pending)
        new_tt = [u for u in new_tt if tdate[u] is None]
    if new_tt and not first_run:
        _note(notes, "base_timetable_changed", "issue", "base:%s" % "|".join(new_tt),
              "new regular timetable linked on the schedules page: %s (effective %s); update RailMe static "
              "before trusting diffs" % (new_tt, base["effective"]), urls=new_tt)
    elif pbase and (pbase.get("links") != base["links"] or pbase.get("effective") != base["effective"]) and tt:
        _note(notes, "base_timetable_text_changed", "info", "basetxt:%s" % "|".join(base["effective"]),
              "timetable block changed without a new timetable URL: %s -> %s" % (pbase, base))
    if not tt and authoritative and pbase and pbase.get("links"):
        _note(notes, "base_timetable_link_missing", "info", "basemiss", "no timetable link found on the page")
    known_tt |= set(tt)
    if pointers and page_status == "pointer_only":
        _note(notes, "pointer_only", "info", "ptr", "special section only points to another page: %s" %
              [p["url"] for p in pointers])

    # ---------------- hand-off to the builder (see module docstring and docs/DISCOVERY.md)
    g_by_date = {g["service_date"]: g for g in groups}
    publish = []
    for it in out_items:
        if it.get("status_group") not in ("use", "use_alert_only"):
            continue
        if it["status"] not in PUBLISHABLE:
            continue
        if it["service_date"] < yesterday:
            continue
        mode = "pdf" if it["status"] in PDF_OK and it["status_group"] == "use" else "alert_only"
        reason = None if mode == "pdf" else ("multiple_documents" if it["status_group"] == "use_alert_only"
                                             else it["status"])
        publish.append(dict(service_date=it["service_date"], url=it["url"], sha256=it["sha256"], mode=mode,
                            directions=it.get("directions"), date_sources=it["date_sources"],
                            advisory=it["advisory"],
                            href=it["href"], final_url=it["final_url"], local_path=it["local_path"],
                            bytes=it["bytes"], http_status=it["http_status"], kind=it["kind"], stale=it["stale"],
                            meta_error=it.get("meta_error"), link_text=it["link_text"], label=it["label"],
                            title=it["title"], status=it["status"], status_group=it["status_group"],
                            group_status=g_by_date[it["service_date"]]["status"],
                            trip_updates_allowed=(mode == "pdf"), alert_only_reason=reason,
                            date=it["date_decision"], change=it.get("change"),
                            **({"carried": dict(it["carried"])} if it.get("carried") else {})))
    publish.sort(key=lambda x: (x["service_date"], x["url"]))
    if not authoritative:
        # a page that is not understood hands nothing to the builder (the builder keeps its previous output); its
        # items stay in result['items'] for the run summary
        publish = []
    # a published file whose line keeps its link but whose own text says there is no special ("Thursday, December 31,
    # 2026 - CANCELLED"). Wording like "select trains cancelled" can describe a real special, so it stays published;
    # the owner is told and can suppress it. Only files in publish (not a superseded original next to its _Rev1) that
    # are not carried. Checked: the link text, or the line's text unless a date other than the item's stands BEFORE
    # the wording (another line merged into the item; a date after it, as in "CANCELLED, rescheduled to Saturday,
    # January 9", is part of the cancellation)
    pub_urls = {p["url"] for p in publish}
    for it in out_items:
        if it["url"] not in pub_urls or it.get("carried") or not it.get("service_date"):
            continue
        lt = it.get("link_text") or ""
        lbl = it.get("label") or ""      # the item's text outside its links (scan_page texts)
        m_ = EMPTY_RX.search(lbl)
        d_pre = parse_text_date(lbl[:m_.start()], today)[0] if m_ else None
        if (m_ and (d_pre is None or d_pre.isoformat() == it["service_date"])) or EMPTY_RX.search(lt):
            _note(notes, "linked_item_says_no_special", "issue", "cxl:%s" % it["url"],
                  "%s for %s is listed with a link, but its line says %r: it is STILL PUBLISHED as listed. If PATCO "
                  "cancelled that special, add its URL to the owner suppress file (patco_hourly.py --suppress-file; "
                  "patco/suppress_urls.json in the railme-realtime repo)"
                  % (filename_of(it["url"]), it["service_date"], (lbl or lt)[:160]), url=it["url"])
    publish_by_date = []
    for d in sorted(set(p["service_date"] for p in publish)):
        fl = [p for p in publish if p["service_date"] == d]
        g = g_by_date[d]
        modes = set(p["mode"] for p in fl)
        published = set(p["url"] for p in fl)
        status_of = {it["url"]: it["status"] for it in out_items if it.get("service_date") == d}
        publish_by_date.append(dict(
            service_date=d, mode=modes.pop() if len(modes) == 1 else "mixed",
            trip_updates_allowed=all(p["trip_updates_allowed"] for p in fl),
            alert_only_reasons=sorted(set(p["alert_only_reason"] for p in fl if p["alert_only_reason"])),
            date_status=max((p["date"]["status"] for p in fl), key=lambda s: _DATE_STATUS_RANK[s]),
            date_notes=[dict(n, url=p["url"]) for p in fl for n in p["date"]["notes"]],
            group=dict(status=g["status"], urls=g["urls"], directions=g["directions"], superseded=g["superseded"],
                       revisions=g["revisions"], revision_chosen=g["revision_chosen"], duplicates=g["duplicates"],
                       unpublished=[dict(url=u, status=status_of.get(u)) for u in g["urls"] if u not in published]),
            files=fl))
    # what the next run needs to re-emit a carried entry as the same hand-off (tracked items, module docstring)
    if authoritative:
        handoff = {}
        for p in publish:
            if p["service_date"] >= yesterday:   # yesterday too (tracked_items since=yesterday)
                handoff[p["url"]] = {"service_date": p["service_date"], "status": p["status"], "mode": p["mode"],
                                     "sha256": p["sha256"], "kind": p["kind"], "href": p["href"],
                                     "link_text": p["link_text"], "label": p["label"], "advisory": p["advisory"],
                                     "meta": dict(meta_of.get(p["url"]) or {})}
    else:
        handoff = dict(prev_hand) if "handoff" in prev else None   # an older state without a hand-off stays one

    sev = {"issue": 0, "info": 1}
    notes.sort(key=lambda n: (sev.get(n["severity"], 2), n["code"], n["key"]))
    state = {"version": VERSION, "fetched_at": now.isoformat(), "items": state_items,
             "known_hosts": sorted(known_hosts), "base_timetable": base if (base["links"] or base["effective"]) else pbase,
             "known_timetables": sorted(known_tt),
             "unrecognized_runs": unrec, "fetch_fail_runs": fail_runs,
             "withdraw_pending": withdraw_pending, "outside_runs": outside_runs, "withdrawn": withdrawn_open,
             **({"listed_nolink_runs": nolink_runs} if nolink_runs else {}),
             **({"owner_suppressed": owner_suppressed} if owner_suppressed else {}),
             **({"handoff": handoff} if handoff is not None else {}),
             **({"handoff_fetched_at": now.isoformat() if authoritative else
                 (prev.get("handoff_fetched_at") or prev.get("fetched_at"))} if handoff is not None else {}),
             "page_sha256": hashlib.sha256(page_html if isinstance(page_html, bytes) else page_html.encode("utf-8", "surrogatepass")).hexdigest()}
    return {"version": VERSION, "handoff_schema": HANDOFF_SCHEMA, "date_rule": PD.RULE,
            "fetched_at": now.isoformat(), "page_url": page_url, "page_status": page_status,
            "authoritative": authoritative, "sections": [dict({"heading": s["heading"], "tag": s["heading_tag"],
                                                               "items": len(s["items"]), "empty_marker": s["empty_marker"]},
                                                              **({"empty_list": True} if s.get("empty_list") else {}))
                                                         for s in secs],
            "items": out_items, "groups": groups, "publish": publish, "publish_by_date": publish_by_date,
            "pointers": pointers, "undated": undated,
            **({"dated_without_link": nolink} if nolink else {}),
            "base_timetable": base, "changes": changes, "notifications": notes,
            "issue_keys": sorted(set(n["key"] for n in notes if n["severity"] == "issue")), "state": state}


def _folder_date(folder):
    """Date in a RailMe folder name (patco_20251201_faresV2 -> 2025-12-01), else None."""
    m = re.search(r"(?<!\d)(20\d{2})(\d{2})(\d{2})(?!\d)", folder or "")
    try:
        return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None
    except ValueError:
        return None


def _slash_date(s):
    """'12/1/2025' or '12/1/25' -> date, else None."""
    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{2}|\d{4})$", (s or "").strip())
    if not m:
        return None
    y = int(m.group(3))
    try:
        return dt.date(y + 2000 if y < 100 else y, int(m.group(1)), int(m.group(2)))
    except ValueError:
        return None


def candidate_urls(page_html, page_url, prev_state=None, today=None, horizon_days=7, suppress_urls=()):
    """Pre-fetch pass for the fetch layer: every link in the special section(s) plus the regular-timetable links
    (timetable_urls; a special whose link text says "timetable" is not one), resolved and percent-encoded exactly as
    discover() keys them. Returns (urls, timetable_urls), both sorted and deduplicated.
    With prev_state and today, also every TRACKED item of the previous run (tracked_items, from yesterday on) that
    this page links outside the special section(s), under its tracked URL, so that the fetch layer keeps its metadata
    current (one conditional GET each). URLs in suppress_urls (norm_url) are left out; a suppressed timetable link is
    not fetched either (discover() still treats it as the regular timetable)."""
    page = scan_page(page_html, page_url)
    sup = suppressed_norms({"suppress_urls": list(suppress_urls or ())})
    urls = []
    for s in page["sections"]:
        for it in s["items"]:
            for ln in it["links"]:
                h = (ln["href"] or "").strip()
                if h and not h.startswith(("#", "mailto:", "tel:", "javascript:")):
                    u = resolve_href(page_url, h)
                    if u is not None and urlsplit(u).scheme.lower() in ("http", "https") and norm_url(u) not in sup:
                        urls.append(u)
    tt = timetable_urls(page, page_url, prev_state)
    if prev_state and today is not None:
        tr = {norm_url(k): k for k in tracked_items(prev_state, today, horizon_days, exclude=tt,
                                                    since=today - dt.timedelta(days=1))}
        for l in page.get("other_links") or []:
            u = resolve_href(page_url, (l.get("href") or "").strip())
            if u is not None and norm_url(u) in tr and norm_url(u) not in sup and \
                    urlsplit(u).scheme.lower() in ("http", "https"):
                urls.append(tr[norm_url(u)])
    tt = [u for u in tt if norm_url(u) not in sup]
    return sorted(set(urls)), sorted(set(tt))


def main(argv):
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("page")
    ap.add_argument("--page-url", default="https://www.ridepatco.org/schedules/schedules.asp")
    ap.add_argument("--fetched-at", required=True, help="ISO time with offset, e.g. 2026-12-24T09:00-05:00")
    ap.add_argument("--files")
    ap.add_argument("--prev")
    ap.add_argument("--cfg")
    ap.add_argument("--out")
    a = ap.parse_args(argv)
    html = open(a.page, "rb").read()
    files = json.load(open(a.files)) if a.files else {}
    prev = json.load(open(a.prev)) if a.prev else None
    cfg = json.load(open(a.cfg)) if a.cfg else {}
    res = discover(html, a.page_url, dt.datetime.fromisoformat(a.fetched_at), files, prev, cfg)
    s = json.dumps(res, indent=1, sort_keys=True)
    if a.out:
        open(a.out, "w").write(s + "\n")
    else:
        print(s)


if __name__ == "__main__":
    main(sys.argv[1:])
