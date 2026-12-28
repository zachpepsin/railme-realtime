"""patco_dates.py - the ONE service-date rule for PATCO special-schedule PDFs.

Shared by discovery (patco_discover.py) and the feed builder (patco_build_feed.py --policy owner), so both decide
the same date. docs/DISCOVERY.md also summarizes the rule. Pure: no I/O, no clock, no environment, no randomness.
The same arguments always give the same result (lists sorted, no sets leak).

Main entry point
----------------
    decide_service_date(title, link_text, filename, ref, item_text=None, policy="alert_link_date") -> dict

  title      str|None  the PDF title line as extracted from the PDF, e.g. "THURSDAY, 12/24" (pass the raw
                       title text, NOT a parser's service_date, which may already be a filename fallback)
  link_text  str|None  the text of the link on PATCO's page, e.g. "Thursday, December 24, 2026"
  filename   str|None  the URL or the file name; only the percent-decoded basename is read
  ref        date | datetime   reference time: the time the page/PDF was fetched. An aware datetime is converted
                       to America/New_York first; a naive datetime or a date is taken as New York local.
                       Years are inferred relative to it (see choose_year).
  item_text  str|None  the item's other text on PATCO's page (2018-22 layout: a bold label such as
                       "Sunday, 12/9 | Westbound 9:00P-12:00A" with link text "View Special Schedule Departures
                       (PDF)"). It stands in for the link text only when the link text carries no date, and is
                       then reported under the source name "item_text".
  policy     "alert_link_date" (default) | "hold"   what to do when no two sources agree.

Rule
----
  Sources: pdf_title, link_text (or item_text, see above), filename.
  1. Title and link text agree -> that date. A different filename date is an info note.
  2. Otherwise any two sources agreeing decide the date (title+filename, or link text+filename).
     With three sources two different agreeing pairs cannot exist, so "title preferred" only means the title
     is listed first in `basis`. The dissenting source becomes a note: link text -> info,
     PDF title -> issue (the PDF itself names another day; the date is still decided, the owner is told).
  3. A date from the title alone, or from the link text alone (no filename date), counts on its own.
  4. A filename date alone never counts: status "undated", nothing published, notification.
  5. Two or three sources and no two agree: status "conflict_alert_only" = publish an ALERT ONLY on the
     link-text date (what riders see on PATCO's page), no trip updates, notification. policy="hold" gives
     "conflict_hold" (publish nothing) instead. A conflict without any link-text date (title vs filename only)
     has nothing riders see to alert on, so it is always "conflict_hold".
  Per source, before the rule:
  * Weekday typos are tolerated: only the first three letters are read ("SUNDAYY", "Tueday", "Thurs.").
  * Year inference: an explicit year is used as printed; otherwise the matching date (weekday-checked when a
    weekday is printed) nearest to ref within [ref-14 d, ref+120 d], dates in the past counted double
    (New Year: "FRIDAY, 1/1" seen on 2026-12-30 -> 2027-01-01; "THURSDAY, 12/31" seen on 2027-01-02 -> 2026-12-31).
  * A PDF title whose weekday matches its M/D in no nearby year is NOT used (issue note
    title_weekday_mismatch). A link/item text with such a weekday keeps its date (info note link_weekday_mismatch).
  * An M/D with no matching date inside the window is unusable (info note date_out_of_window).

Result
------
  {"rule": "patco-dates-1",
   "ref_date": "YYYY-MM-DD",
   "service_date": "YYYY-MM-DD"|None,  # decided date; on conflict_alert_only the link-text date (alert only)
   "status": "agreed" | "agreed_majority" | "single_source" | "conflict_alert_only" | "conflict_hold" | "undated",
   "decided": bool,                    # status in agreed / agreed_majority / single_source
   "action": "publish" | "alert_only" | "hold",   # publish = alert + trip updates may be built (date-wise)
   "trip_updates_allowed": bool,       # == decided
   "notify": bool,                     # True if any note has severity "issue"
   "basis": [sources agreeing with service_date],  # order: pdf_title, link_text|item_text, filename
   "dissent": [present sources that name another date],
   "sources": {source: "YYYY-MM-DD"},  # usable dates only (discovery's date_sources is a copy of it)
   "page_text_source": "link_text"|"item_text"|None,
   "found": {source: {"text", "date", "weekday_stated", "year", "weekday_mismatch", "unresolved"}},
   "notes": [{"code", "severity": "issue"|"info", "message"}],   # in a fixed order
   "policy": "alert_link_date"|"hold"}  # the policy argument

Helpers (also used by discovery): parse_text_date, choose_year, filename_date, filename_of, has_date_token.
"""
import datetime as dt
import os
import re
from urllib.parse import unquote, urlsplit
from zoneinfo import ZoneInfo

RULE = "patco-dates-1"
TZ = ZoneInfo("America/New_York")
WINDOW_BACK_DAYS = 14
WINDOW_AHEAD_DAYS = 120

MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
          "november", "december"]
MON_ABBR = {m[:3]: i + 1 for i, m in enumerate(MONTHS)}
MON_ABBR["sept"] = 9
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
WD3 = {w[:3]: i for i, w in enumerate(WEEKDAYS)}

# only the first three letters of a weekday are read: "SUNDAYY", "Tueday", "Thurs." all count
WD_RX = r"(?P<wd>mon|tue|wed|thu|fri|sat|sun)[a-z]*\.?,?\s+"
# "Thursday, December 24, 2026"  /  "December 24, 2026"  /  "Dec. 24"
# the month word must be a whole month name or abbreviation: "MARATHON 5K" is not March 5, "SEPARATE 2-CAR" is not
# September 2
MONTH_WORD_RX = (r"(?P<mon>jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
                 r"sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\b")
LONG_DATE_RX = re.compile(r"(?:\b" + WD_RX + r")?\b" + MONTH_WORD_RX + r"\.?\s+"
                          r"(?P<day>\d{1,2})(?:st|nd|rd|th)?(?:,?\s*(?P<year>20\d\d))?(?!\d)", re.I)
# an older, looser pattern (any word starting with a month abbreviation counts as a month), kept only for comparing
# against LONG_DATE_RX. Nothing in this repo uses it, the date rule included.
LONG_DATE_RX_PRE_V5R2 = re.compile(r"(?:\b" + WD_RX + r")?\b(?P<mon>jan|feb|mar|apr|may|jun|jul|aug|sept|sep|oct|nov|dec)"
                                   r"[a-z]*\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?(?:,?\s*(?P<year>20\d\d))?(?!\d)", re.I)
# "Sunday, 10/28"  /  "SATURDAY, 12/26"  /  "Tuesday 9/4/18"
NUM_DATE_RX = re.compile(r"(?:\b" + WD_RX + r"|\b)(?P<m>\d{1,2})/(?P<d>\d{1,2})(?:/(?P<y>\d{2,4}))?(?![\d/])", re.I)
FILE_DATE_RXS = [
    (re.compile(r"(?<!\d)(20\d\d)[-_](\d{1,2})[-_](\d{1,2})(?!\d)"), "ymd"),
    (re.compile(r"(?<!\d)(\d{1,2})-(\d{1,2})-(\d{2})(?!\d)"), "mdy"),
    (re.compile(r"(?<!\d)(20\d\d)(\d\d)(\d\d)(?!\d)"), "ymd"),
]

STATUSES = ("agreed", "agreed_majority", "single_source", "conflict_alert_only", "conflict_hold", "undated")
DECIDED = ("agreed", "agreed_majority", "single_source")
POLICIES = ("alert_link_date", "hold")
SOURCE_ORDER = ("pdf_title", "link_text", "item_text", "filename")


# ----------------------------------------------------------------------------------------- per-source parsing
def has_date_token(text):
    return bool(text) and bool(LONG_DATE_RX.search(text) or NUM_DATE_RX.search(text))


def choose_year(m, d, ref, wd=None, back=WINDOW_BACK_DAYS, ahead=WINDOW_AHEAD_DAYS):
    """Nearest date to ref with month m / day d (and weekday wd, if given) within [ref-back, ref+ahead].
    Past dates count double, so a date a few days ahead beats one a few days back."""
    best = None
    for y in (ref.year - 1, ref.year, ref.year + 1):
        try:
            c = dt.date(y, m, d)
        except ValueError:
            continue
        if wd is not None and c.weekday() != wd:
            continue
        delta = (c - ref).days
        if -back <= delta <= ahead:
            key = (abs(delta) if delta >= 0 else abs(delta) * 2, c)
            if best is None or key < best[0]:
                best = (key, c)
    return best[1] if best else None


_choose_year = choose_year      # older private name; nothing in this repo uses it (patco_discover has its own alias)


def ref_date(ref):
    """date | datetime -> the New York calendar date used as the year-inference reference."""
    if isinstance(ref, dt.datetime):
        if ref.tzinfo is not None:
            ref = ref.astimezone(TZ)
        return ref.date()
    if isinstance(ref, dt.date):
        return ref
    raise TypeError("ref must be a datetime.date or datetime.datetime, not %r" % type(ref).__name__)


def _date_matches(text):
    """Every long (month name) and numeric (M/D) date match in text, in the order they are stated (by start
    position; a long match first when both start at one place), so 'Sunday, 12/27 ... until Dec 28' gives 12/27."""
    ms = [(m.start(), 0, m, LONG_DATE_RX) for m in LONG_DATE_RX.finditer(text)]
    ms += [(m.start(), 1, m, NUM_DATE_RX) for m in NUM_DATE_RX.finditer(text)]
    return [(m, rx) for _, _, m, rx in sorted(ms, key=lambda x: (x[0], x[1]))]


def parse_text_date(text, ref):
    """First date stated in text. Returns (date|None, info dict). Year: explicit, else inferred from ref
    (choose_year; weekday-checked when a weekday is given; if no weekday-matching date is in the window, the
    date without the weekday check is returned with info['weekday_mismatch'])."""
    if not text:
        return None, {}
    ref = ref_date(ref)
    for m, rx in _date_matches(text):
        g = m.groupdict()
        wd = WD3.get((g.get("wd") or "")[:3].lower()) if g.get("wd") else None
        if rx is LONG_DATE_RX:
            mon = MON_ABBR.get(g["mon"][:4].lower().rstrip(".")) or MON_ABBR.get(g["mon"][:3].lower())
            day, year = int(g["day"]), g.get("year")
        else:
            mon, day, year = int(g["m"]), int(g["d"]), g.get("y")
            if not 1 <= mon <= 12:
                continue
        info = {"text": m.group(0).strip(), "weekday_stated": WEEKDAYS[wd] if wd is not None else None}
        if year:
            y = int(year)
            y = y + 2000 if y < 100 else y
            try:
                d = dt.date(y, mon, day)
            except ValueError:
                continue
            info["year"] = "explicit"
            if wd is not None and d.weekday() != wd:
                info["weekday_mismatch"] = True
            return d, info
        d = choose_year(mon, day, ref, wd)
        if d is None and wd is not None:
            d2 = choose_year(mon, day, ref, None)
            if d2:
                info["weekday_mismatch"] = True
                info["year"] = "inferred"
                return d2, info
        if d is None:
            info["unresolved"] = True
            return None, info
        info["year"] = "inferred"
        return d, info
    return None, {}


def filename_of(url_or_name):
    """Percent-decoded basename of a URL path or of a plain file name. Never raises: a URL urllib cannot split
    (e.g. an unbalanced '[' in the host) is cut at '?' / '#' by hand."""
    if not url_or_name:
        return ""
    try:
        path = urlsplit(url_or_name).path
    except ValueError:
        path = re.split(r"[?#]", url_or_name, 1)[0]
    return unquote(os.path.basename(path))


def filename_date(url_or_name):
    """Date in a file name: YYYY-MM-DD / YYYY_M_D (any mix of - and _), M-D-YY, YYYYMMDD. None if absent."""
    base = filename_of(url_or_name)
    for rx, kind in FILE_DATE_RXS:
        for m in rx.finditer(base):
            try:
                if kind == "ymd":
                    return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
                return dt.date(2000 + int(m.group(3)), int(m.group(1)), int(m.group(2)))
            except ValueError:
                continue
    return None


# ----------------------------------------------------------------------------------------- the rule
def _found(d, info):
    out = {"text": info.get("text"), "date": d.isoformat() if d else None,
           "weekday_stated": info.get("weekday_stated"), "year": info.get("year"),
           "weekday_mismatch": bool(info.get("weekday_mismatch")), "unresolved": bool(info.get("unresolved"))}
    return out


def decide_service_date(title, link_text, filename, ref, item_text=None, policy="alert_link_date"):
    """The shared date rule (see module docstring). Pure function."""
    if policy not in POLICIES:
        raise ValueError("policy must be one of %s, not %r" % (POLICIES, policy))
    for name, v in (("title", title), ("link_text", link_text), ("filename", filename), ("item_text", item_text)):
        if v is not None and not isinstance(v, str):
            raise TypeError("%s must be str or None, not %r" % (name, type(v).__name__))
    rd = ref_date(ref)
    notes = []

    def note(code, severity, msg):
        notes.append({"code": code, "severity": severity, "message": msg})

    found = {}
    # --- PDF title
    T, T_info = parse_text_date(title, rd) if title else (None, {})
    if title and (T or T_info):
        found["pdf_title"] = _found(T, T_info)
    if T is not None and T_info.get("weekday_mismatch"):
        note("title_weekday_mismatch", "issue",
             "PDF title %r: the weekday does not match the date in any nearby year; title date not used" % title)
        T = None
    elif T is None and T_info.get("unresolved"):
        note("date_out_of_window", "info", "PDF title %r: no matching date between %s and %s" % (
            title, rd - dt.timedelta(days=WINDOW_BACK_DAYS), rd + dt.timedelta(days=WINDOW_AHEAD_DAYS)))
    # --- link text, else item text
    L, L_info = parse_text_date(link_text, rd) if link_text else (None, {})
    L_src = "link_text"
    if L is None and link_text and L_info.get("unresolved"):
        found["link_text"] = _found(None, L_info)
    if L is None:
        L2, L2_info = parse_text_date(item_text, rd) if item_text else (None, {})
        if L2 is not None or L2_info:
            L, L_info, L_src = L2, L2_info, "item_text"
    if L is not None or L_info:
        found[L_src] = _found(L, L_info)
    if L is not None and L_info.get("weekday_mismatch"):
        note("link_weekday_mismatch", "info",
             "%s %r: the weekday does not match its date (date kept)" % (L_src.replace("_", " "), L_info.get("text")))
    if L is None and L_info.get("unresolved"):
        note("date_out_of_window", "info", "%s %r: no matching date between %s and %s" % (
            L_src.replace("_", " "), L_info.get("text"), rd - dt.timedelta(days=WINDOW_BACK_DAYS),
            rd + dt.timedelta(days=WINDOW_AHEAD_DAYS)))
    # --- filename
    F = filename_date(filename) if filename else None
    if F is not None:
        found["filename"] = {"text": filename_of(filename), "date": F.isoformat(), "weekday_stated": None,
                             "year": "explicit", "weekday_mismatch": False, "unresolved": False}

    srcs = [(k, v) for k, v in (("pdf_title", T), (L_src, L), ("filename", F)) if v is not None]
    sources = {k: v.isoformat() for k, v in srcs}
    sd, status, basis = None, None, []
    if T is None and L is None:
        status = "undated"
        if F is not None:
            note("filename_only", "issue", "only the filename carries a date (%s); a filename alone never "
                                           "decides the service date" % F)
        else:
            note("no_date", "issue", "no date in the PDF title, the link text or the filename")
    elif T is not None and L is not None and T == L:
        sd, status = T, ("agreed" if F in (None, T) else "agreed_majority")
        if F is not None and F != T:
            note("filename_date_differs", "info", "filename date %s differs from the PDF title and %s (%s)" % (
                F, L_src.replace("_", " "), T))
    elif T is not None and F is not None and T == F:
        sd, status = T, ("agreed" if L is None else "agreed_majority")
        if L is not None:
            note("link_date_differs", "info", "%s says %s; the PDF title and the filename say %s" % (
                L_src.replace("_", " "), L, T))
    elif L is not None and F is not None and L == F:
        sd, status = L, ("agreed" if T is None else "agreed_majority")
        if T is not None:
            note("title_date_differs", "issue", "the PDF title says %s; %s and filename say %s (date decided "
                                                "by the two that agree)" % (T, L_src.replace("_", " "), L))
    elif len(srcs) == 1:
        sd, status = srcs[0][1], "single_source"
        note("title_only" if srcs[0][0] == "pdf_title" else "link_text_only", "info",
             "only the %s carries a date (%s)" % (srcs[0][0].replace("_", " "), srcs[0][1]))
    else:
        # two or three sources, no two agree
        if L is not None and policy == "alert_link_date":
            sd, status = L, "conflict_alert_only"
            note("date_conflict", "issue", "dates disagree %s: alert only on the %s date %s (what riders see on "
                                           "PATCO's page), no trip updates" % (sources, L_src.replace("_", " "), L))
        else:
            status = "conflict_hold"
            if L is None:
                note("conflict_without_link_date", "issue", "dates disagree %s and the page shows no date to alert "
                                                            "on: nothing published" % sources)
            else:
                note("date_conflict", "issue", "dates disagree %s: nothing published (policy hold)" % sources)
    if sd is not None:
        basis = [k for k, v in srcs if v == sd]
    dissent = [k for k, v in srcs if sd is None or v != sd]
    decided = status in DECIDED
    action = "publish" if decided else ("alert_only" if status == "conflict_alert_only" else "hold")
    return {"rule": RULE, "ref_date": rd.isoformat(), "service_date": sd.isoformat() if sd else None,
            "status": status, "decided": decided, "action": action, "trip_updates_allowed": decided,
            "notify": any(n["severity"] == "issue" for n in notes), "basis": basis, "dissent": dissent,
            "sources": sources, "page_text_source": L_src if L is not None else None,
            "found": found, "notes": notes, "policy": policy}
