#!/usr/bin/env python3
"""Build PATCO's GTFS-Realtime parts (Service Alerts and TripUpdates) from special-schedule PDFs.

This is the build step of the hourly job (patco_hourly.py). It reads local files only: discovery, fetching and
parsing run before it. The hourly job calls it like this:

  python -I patco_build_feed.py --discovery-result discover_result.json --parsed-map URL2PARSE.json \
      --gtfs RAILME_GTFS_DIR --static-version PROD_CSV_FOLDER --feed-data-folder FEEDDATA_FOLDER \
      --policy owner --reflected-text --plain-alerts --now 2026-12-24T12:00 --horizon-days 7 --tu-horizon-days 7 \
      --out-dir OUT --state OUT/builder_state.json [--withhold-trip-updates YYYY-MM-DD ...] [--alerts-only]

Inputs:
  --discovery-result  patco_discover's hand-off (schema patco-discovery-handoff-1, docs/DISCOVERY.md). Its
                      publish_by_date list is the input: discovery's decided dates, split_by_direction pairs (one
                      westbound-only and one eastbound-only PDF, merged into one item), multiple_documents (one
                      whole-day conflict alert) and alert-only entries (an alert, no trip updates). Needs
                      --policy owner; replaces --schedules-html / --item.
  --parsed-map        JSON {url: parse JSON path or null}: the parser output of each PDF.
  --gtfs              the static GTFS folder RailMe ships. DELETED trip_ids and the stops of NEW trips come from it,
                      so it must be exactly the folder named by --static-version.
  --feed-data-folder  the prodCsvFolder feedData.json names now. If it differs from --static-version, no trip
                      updates are published (their trip_ids would not match the app's schedule).
  --schedules-html, --parsed-dir, --item   the other way in, for manual runs and tests: a saved schedules.asp
                      page plus parse files named <pdf basename>.json, or DATE,URL,PARSED.json items. The hourly job
                      does not use them.

Outputs (in --out-dir): patco_alerts.pb, patco_trip_updates.pb, patco_alerts_plain.pb (--plain-alerts), a .textproto
dump of each, decisions.json (per item: mode, reasons, human-check flag, windows), findings.json (deduplicated
findings and the notifications built from them, one GitHub issue per key), summary.md, printed_as_given.json
(--parse-v3) and the state file (--state, default OUT/state.json), which keeps each part's header.timestamp while
its content does not change.

The owner rule (--policy owner) is described in docs/POLICY_OWNER.md. In short:
- The service date comes from patco_dates.decide_service_date, the same rule discovery uses.
- A date with no RailMe trip, or a PDF with no fully highlighted row, uses the whole PDF and gets a whole-day alert.
- Otherwise each highlighted block of the PDF replaces the RailMe trips between its neighbouring non-highlighted rows
  (DELETED + NEW trip updates). Outside the block windows, and in a direction with no highlighted row, RailMe stays
  as it is.
- A direction the PDF has no table for always stays as RailMe.
- Every RailMe train the feed deletes must run at least partly inside an alert window. A self-check enforces this:
  if it fails, the item gets a whole-day alert, no trip updates and a notification.

Alert wording (--reflected-text): an alert ends "...PATCO is operating on a special schedule." only when this run's
output holds trip updates of its date (within --tu-horizon-days, built without error). Every other alert ends
"...special schedule that is not reflected in RailMe." No alert claims that RailMe shows the special times, because
RailMe 4.0.x reads the same file and ignores its trip updates. --plain-alerts also writes patco_alerts_plain.pb, with
every alert in the "not reflected" wording: the combine step publishes it when the trip updates cannot be published.

Failure isolation (--policy owner): an error while evaluating one PDF, or while building one date's trip updates,
costs only that PDF's or that date's trip updates. Its alert is still published, worded "not reflected", and a
notification is raised. --withhold-trip-updates DATE drops one date's trip updates the same way; the hourly job uses
it when the validator rejects that date's trip updates.

Other modes (--scope highlight|whole|band, --policy v3i|v3i_guard) are kept in the code but not used by the hourly
job. Without --policy, --scope highlight is the default, so pass --policy owner to get the owner rule. The other
modes differ in how much of a partially highlighted PDF they publish and in which cross-checks they run (PATCO's
own GTFS, the regular timetable, earlier special PDFs); see the --scope and --policy help.

Exit codes: 0 outputs written; 2 refused and no feed files written (a discovery result with the wrong schema or not
authoritative, a saved schedules page with no 'Special Schedule(s)' heading, or bad arguments). Any other error ends
with a traceback (exit 1).
All fetched content (HTML, PDFs, parse JSON) is treated as data only.
"""
import argparse
import datetime as dt
import hashlib
import html.parser
import json
import os
import re
import sys
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # our own (trusted) scripts dir; -I drops it
import patco_special_diff as D  # noqa: E402
import patco_dates as PDT  # noqa: E402  (the ONE service-date rule, shared with discovery)

from google.protobuf import text_format  # noqa: E402
from google.transit import gtfs_realtime_pb2 as rt  # noqa: E402

TZ = ZoneInfo("America/New_York")
MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
          "November", "December"]
DIR_ID = {"westbound": 0, "eastbound": 1}          # both RailMe and PATCO GTFS: 0 = to Philadelphia
DIR_LETTER = {"westbound": "W", "eastbound": "E"}
HOLIDAY_RE = re.compile(r"christmas|newyear|new_?years|thanksgiving|holiday|july|independence|memorial|labor|"
                        r"president|mlk|juneteenth|easter", re.I)
WEATHER_RE = re.compile(r"snow|storm|weather|hurricane", re.I)
# PATCO's file-name convention since 2022: [TW_]YYYY-MM-DD[_Label][_RevN].pdf (the date parts may also be joined by _)
FNAME_RE = re.compile(r"^(?:(TW)_)?(\d{4})[-_](\d{2})[-_](\d{2})(?:_(?!(?:rev|ver|v)\d)([A-Za-z][A-Za-z0-9-]*))?"
                      r"(?:_((?:rev|ver|v)\d+))?\.(pdf|jpe?g|png)$", re.I)

# ------------------------------------------------------------------------------------------ gates
MIN_TRIPS_PER_DIRECTION = 20
MIN_BASELINE_KEPT = 0.25          # below this share of baseline trips kept, suspect a wrong baseline/day type
MIN_OFFICIAL_AGREEMENT = 0.90     # needed when the baseline has no service at all that day (e.g. 12/25)
WHOLE_DAY_SPAN_MIN = 18 * 60      # windows spanning >= 18 h are described as the whole day
TU_GRACE_MIN = 60                 # keep a TripUpdate until its trip's last arrival + this


def ordinal(n):
    return "%d%s" % (n, "th" if 11 <= n % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th"))


def service_base(date):
    """The start of the GTFS service day of `date`, which GTFS times count from: noon minus 12 h. That is midnight,
    except on the days the clocks change."""
    noon = dt.datetime(date.year, date.month, date.day, 12, 0, tzinfo=TZ)
    return int(noon.timestamp()) - 12 * 3600


def posix(date, minutes, fold=0):
    """The POSIX time of a time printed in the PDF of `date`: `minutes` after midnight (1440 and later are on the next
    day), as a New York clock reads it. A PDF prints clock times, so on the days the clocks change they are not
    counted from the start of the GTFS service day. A time in the hour the clocks change can be read two ways: with
    the clock before the change (fold=0: the first 1:00-1:59 when the clocks go back) or after it (fold=1: the second
    one). A skipped time (2:00-2:59 when the clocks go forward) is an hour later with fold=0 than with fold=1."""
    clock = dt.datetime(date.year, date.month, date.day) + dt.timedelta(minutes=int(minutes))
    return int(clock.replace(tzinfo=TZ, fold=fold).timestamp())


def posix_window(date, a, b):
    """(earliest, latest) POSIX time a time from `a` to `b` minutes can be: printed in the PDF (see posix; the two
    readings differ only in the hour the clocks change) or a RailMe GTFS time (minutes after the service day begins,
    see service_base), as the windows of the deleted RailMe trains are. The start and the end of a window that covers
    every train in it, however it is read. When neither the day nor the night after it has a clock change, all the
    readings are the same."""
    ts = [posix(date, m, fold=f) for m in range(int(a), int(b) + 1) for f in (0, 1)]
    ts += [service_base(date) + 60 * int(a), service_base(date) + 60 * int(b)]
    return min(ts), max(ts)


def train_times(date, p):
    """{station: POSIX time} of the PDF train `p` (its printed times, see posix). A train crosses a clock change at
    most once, so its stops are read with the clock before the change up to some stop and with the clock after it
    from there on. Of these readings, the one whose largest step between two stops is smallest is used (a step back
    counts by its size): trains take minutes between stops, not an hour. On a tie, the earliest: the first 1:00-1:59
    when the clocks go back, and a skipped time an hour earlier (2:40 as 1:40 standard time) when they go forward."""
    stations = [st for st in D.ORDER[p["direction"]] if st in p["times"]]
    before = [posix(date, p["times"][st]) for st in stations]
    after = [posix(date, p["times"][st], fold=1) for st in stations]
    readings = [before[:k] + after[k:] for k in range(len(stations) + 1)]
    best = min(readings, key=lambda ts: (max([abs(b - a) for a, b in zip(ts, ts[1:])], default=0), ts))
    return dict(zip(stations, best))


def hhmmss(sec):
    return "%02d:%02d:%02d" % (sec // 3600, (sec % 3600) // 60, sec % 60)


# ------------------------------------------------------------------------------------------ schedules.asp
class _SpecialList(html.parser.HTMLParser):
    """Lenient parser for the 'Special Schedule(s)' <UL> (unclosed <LI>, mis-nested </H2></B>, uppercase)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.in_heading = False
        self.heading_text = ""
        self.found_heading = False
        self.in_list = False
        self.done = False
        self.items = []
        self.cur = None
        self.in_a = False
        self.text_since_heading = ""

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if self.done:
            return
        if tag == "h2":
            self.in_heading, self.heading_text = True, ""
        elif tag == "ul" and self.found_heading and not self.in_list:
            self.in_list = True
        elif tag == "li" and self.in_list:
            self._close_item()
            self.cur = {"links": [], "text": ""}
        elif tag == "a" and self.in_list and self.cur is not None:
            href = dict((k.lower(), v) for k, v in attrs).get("href")
            self.cur["links"].append({"href": href, "text": ""})
            self.in_a = True

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag == "h2" and self.in_heading:
            self.in_heading = False
            if re.search(r"special\s+schedule", self.heading_text, re.I):
                self.found_heading = True
        elif tag == "a":
            self.in_a = False
        elif tag == "ul" and self.in_list:
            self._close_item()
            self.in_list, self.done = False, True

    def handle_data(self, data):
        if self.in_heading:
            self.heading_text += data
        if self.in_list and self.cur is not None:
            if self.in_a and self.cur["links"]:
                self.cur["links"][-1]["text"] += data
            else:
                self.cur["text"] += data

    def _close_item(self):
        if self.cur is not None:
            self.items.append(self.cur)
        self.cur = None


def parse_schedules_page(text):
    p = _SpecialList()
    p.feed(text)
    p.close()
    if p.in_list:          # page ended inside the list
        p._close_item()
    out = {"heading_found": p.found_heading, "empty": False, "items": []}
    for it in p.items:
        if not it["links"]:
            if re.search(r"none at this time", it["text"], re.I):
                out["empty"] = True
            continue
        a = it["links"][0]
        m = re.search(r"(%s)\s+(\d{1,2}),\s*(\d{4})" % "|".join(MONTHS), a["text"])
        date = dt.date(int(m.group(3)), MONTHS.index(m.group(1)) + 1, int(m.group(2))) if m else None
        label = re.sub(r"\s+", " ", (it["text"] + " " + " ".join(l["text"] for l in it["links"][1:]))).strip(" |")
        out["items"].append({"url": (a["href"] or "").strip(), "link_text": a["text"].strip(), "date": date,
                             "label": label or None})
    return out


def filename_info(url):
    base = os.path.basename(url.split("?")[0])
    m = FNAME_RE.match(base)
    if not m:
        return {"base": base, "date": None, "tw": False, "label": None, "rev": None}
    return {"base": base, "date": dt.date(int(m.group(2)), int(m.group(3)), int(m.group(4))),
            "tw": bool(m.group(1)), "label": m.group(5), "rev": m.group(6)}


# ------------------------------------------------------------------------------------------ per item
def cause_for(finfo, parsed):
    txt = " ".join([finfo.get("label") or "", finfo["base"]] + [l["text"] for l in (parsed or {}).get("legends", [])])
    if finfo.get("tw") or re.search(r"track work|trackwork", txt, re.I):
        return rt.Alert.MAINTENANCE
    if WEATHER_RE.search(txt):
        return rt.Alert.WEATHER
    if HOLIDAY_RE.search(txt):
        return rt.Alert.HOLIDAY
    return rt.Alert.OTHER_CAUSE


def merge_windows(wins):
    wins = sorted(wins)
    out = []
    for a, b in wins:
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def alert_text(date, windows_by_dir, whole_day, reflected, whole_dir=None):
    """(header, description) of one alert. whole_dir (owner rule, one-direction PDF): a whole-day alert that names
    that direction."""
    day = "%s %s" % (MONTHS[date.month - 1], ordinal(date.day))
    dirs = [d for d in ("westbound", "eastbound") if windows_by_dir.get(d)]
    one_dir = dirs[0] if len(dirs) == 1 and not whole_day else None
    if whole_day and whole_dir:
        one_dir = whole_dir
    header = "Special Schedule\n%s" % day + (" - %s" % one_dir.upper() if one_dir else "")
    # reflected: this date's trip updates are in the same file, so the alert says no more than that there is a
    # special schedule (no claim about what RailMe shows: 4.0.x ignores the trip updates)
    end = "." if reflected else " that is not reflected in RailMe."
    if whole_day:
        who = " for %s trains" % one_dir.upper() if one_dir else ""
        desc = "On %s, PATCO is operating on a special schedule%s%s" % (day, who, end)
        return header, desc
    merged = merge_windows([(a, b) for d in dirs for a, b in windows_by_dir[d]])
    parts = ["from %s to %s" % (D.fmt_12h(a), D.fmt_12h(b)) for a, b in merged]
    spans = parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]
    who = " for %s trains" % one_dir.upper() if one_dir else ""
    desc = "On %s, %s, PATCO is operating on a special schedule%s%s" % (day, spans, who, end)
    return header, desc


def _link_text_for(it):
    """Link text for the date rule: the page's link text; an --item DATE (no link text) stands in for it."""
    if it.get("link_text"):
        return it["link_text"]
    d = it.get("date")
    if isinstance(d, dt.date):
        return "%s %d, %d" % (MONTHS[d.month - 1], d.day, d.year)
    return None


def _date_ref(item, parsed, finfo, args):
    """Year-inference reference of the date rule: discovery's fetched_at (--discovery-result) or --now; for direct
    calls without either (unit tests), the item / filename / parse date."""
    ref = getattr(args, "_date_ref", None)
    if ref is not None:
        return ref
    for d in (item.get("date"), (finfo or {}).get("date")):
        if isinstance(d, dt.date):
            return d
    if parsed and parsed.get("service_date"):
        return dt.date.fromisoformat(parsed["service_date"])
    raise ValueError("no reference date for the date rule (pass --now)")


def owner_date_gate(item, parsed, finfo, args, dec):
    """--policy owner: the service date from patco_dates.decide_service_date (the rule discovery uses: title + link
    text agreeing is enough; any two agreeing decide; title-only / link-text-only counts; filename-only -> undated;
    no two agreeing -> alert only on the link-text date). With --discovery-result the item carries discovery's own
    decision (_date_decision): that one is used, and the builder re-runs the same rule on the PARSER's title as a
    cross-check (a different date or a weaker status -> alert only on discovery's date + notification).
    Every PDF of a split pair is decided on its own; they must give one date.
    Returns True to continue building, False when dec is final (held or alert only)."""
    reasons = dec["reasons"]
    parts = item.get("_parts") or [(item, parsed)]
    ref = _date_ref(item, parsed, finfo, args)
    from_discovery = any(it_.get("_date_decision") for it_, _ in parts)
    per, mismatch, xnotes = [], [], []
    for it_, p_ in parts:
        own = PDT.decide_service_date((p_ or {}).get("title"), _link_text_for(it_), it_["url"], ref,
                                      item_text=it_.get("label"))
        disc = it_.get("_date_decision")
        use = disc or own
        if disc and (own["service_date"] != disc["service_date"] or (disc["decided"] and not own["decided"])):
            mismatch.append("%s: discovery %s %s, parser title %r gives %s %s" % (
                filename_info(it_["url"])["base"], disc["status"], disc["service_date"], (p_ or {}).get("title"),
                own["status"], own["service_date"]))
        elif disc:
            for n in own["notes"]:
                if n["severity"] == "issue" and n["code"] not in {x["code"] for x in disc["notes"]}:
                    reasons.append("info: date cross-check on the parser title (%s): %s" % (n["code"], n["message"]))
                    xnotes.append("%s: %s" % (filename_info(it_["url"])["base"], n["message"]))
        per.append({"url": it_["url"], "status": use["status"], "service_date": use["service_date"],
                    "basis": use["basis"], "notes": use["notes"], "source": "discovery" if disc else "builder",
                    "builder_check": {"status": own["status"], "service_date": own["service_date"]}})
    dates = sorted({p["service_date"] for p in per if p["service_date"]})
    rank = {s: i for i, s in enumerate(PDT.STATUSES)}
    st = max((p["status"] for p in per), key=lambda s: rank[s])
    if len(dates) > 1:
        st = "conflict_alert_only"
        mismatch.append("the PDFs of this item decide different dates %s" % dates)
    sd = dt.date.fromisoformat(dates[0]) if dates else None
    dec["date_rule"] = {"rule": PDT.RULE, "status": st, "service_date": sd.isoformat() if sd else None,
                        "source": "discovery" if from_discovery else "builder", "parts": per}
    dec["_date"] = {"date": sd, "status": st}
    issue_notes = ["%s: %s" % (filename_info(p["url"])["base"], n["message"]) for p in per for n in p["notes"]
                   if n["severity"] == "issue"]
    for p in per:
        for n in p["notes"]:
            if n["severity"] == "info":
                reasons.append("info: date rule (%s): %s" % (n["code"], n["message"]))
    findings = dec.setdefault("_date_findings", [])   # merged into dec["findings"] by main()
    if mismatch:
        findings.append({"kind": "date_crosscheck_mismatch", "severity": "warning", "notify": True,
                         "summary": "; ".join(mismatch) + "; alert only on %s" % sd,
                         "action": "check the PDF title against the listing; trip updates resume when they agree"})
    if xnotes and not mismatch:
        # the parser-read title raised an issue-level date note that discovery's metadata title did not (e.g. the
        # title names another day): the date and the trip updates stand, but the owner is told
        findings.append({"kind": "date_crosscheck_note", "severity": "warning", "notify": True,
                         "summary": "; ".join(xnotes) + "; publishing %s as discovery decided" % sd,
                         "action": "check the PDF title against the listing"})
    if issue_notes and not from_discovery:   # discovery raises its own issue for the notes it decided on
        findings.append({"kind": "service_date_issue", "severity": "warning", "notify": True,
                         "summary": "; ".join(issue_notes)})
    if st in ("undated", "conflict_hold"):
        dec["service_date"] = sd
        dec["hold"] = True
        dec["human_check"] = True
        reasons.append("date rule %s: no service date decided, nothing published" % st)
        dec.update(mode="alert_only", whole_day=True, window_source="none")
        return False
    if st == "conflict_alert_only" or mismatch:
        dec["service_date"] = sd
        reasons.append("date rule %s%s: alert only on %s (the link-text date), no trip updates" % (
            st, " + builder cross-check mismatch" if mismatch else "", sd))
        dec.update(mode="alert_only", whole_day=True, window_source="none")
        return False
    return True


_PARSER_DATE_WARNING = re.compile(r"^title date \d{4}-\d{2}-\d{2} != filename date \d{4}-\d{2}-\d{2}$")


def owner_date_warning_confidence(parsed, conf, reasons):
    """--policy owner, after owner_date_gate decided the date. The parser lowers its confidence to 'review' when the
    title date differs from the file-name date. The date rule has already weighed that disagreement, so that warning
    alone does not lower the confidence here: 'review' goes back to 'high' unless another review or serious warning,
    or an error, remains (checked with the parser's own SERIOUS_RE / REVIEW_RE)."""
    w = list(parsed.get("warnings") or [])
    rest = [x for x in w if not _PARSER_DATE_WARNING.match(x)]
    if conf != "review" or len(rest) == len(w):
        return conf
    import patco_pdf_parse_v3 as PV3   # only for its warning classes (lazy: it imports PyMuPDF)
    if parsed.get("errors") or [x for x in rest if re.search(PV3.SERIOUS_RE, x)] or \
            [x for x in rest if re.search(PV3.REVIEW_RE, x)]:
        return conf
    reasons.append("info: parser warning %r is decided by the date rule (patco_dates): confidence review -> high" %
                   [x for x in w if _PARSER_DATE_WARNING.match(x)][0])
    return "high"


def evaluate_item(item, parsed, g, official, args, same_date_items):
    """Diff + gates. Returns a decision dict (no protobuf yet)."""
    dec = {"url": item["url"], "link_text": item.get("link_text"), "label": item.get("label"),
           "service_date": None, "mode": None, "reasons": [], "human_check": False, "window_source": None,
           "windows": {}, "whole_day": False, "diff": None, "confidence": None}
    finfo = item.get("_file") or filename_info(item["url"])   # _file/_parts: one item made of several PDFs
    dec["file"] = finfo
    if item.get("_parts"):
        dec["split_pair"] = True
        dec["urls"] = list(item.get("urls") or [])
    reasons = dec["reasons"]
    tu_ok = True
    owner = getattr(args, "owner_rule", False)

    def block(msg, human=True):
        nonlocal tu_ok
        tu_ok = False
        reasons.append(msg)
        if human:
            dec["human_check"] = True

    link_date = item.get("date")
    if parsed is None:
        dec["service_date"] = link_date or finfo["date"]
        block("PDF not downloaded/parsed")
        dec.update(mode="alert_only", whole_day=True, window_source="none")
        return dec
    conf = parsed.get("confidence")
    dec["confidence"] = conf
    if owner:
        # --policy owner decides the service date with patco_dates (the rule discovery uses), not with the stricter
        # "any disagreement -> hold" gate below, which only the other modes use
        if not owner_date_gate(item, parsed, finfo, args, dec):
            return dec
        conf = owner_date_warning_confidence(parsed, conf, reasons)
        dec["confidence"] = conf
    if args.parse_v3:
        # parser v3: three independent readings must agree cell by cell; any difference -> alert only + human check
        ag = parsed.get("agreement")
        if ag is None:
            reasons.append("info: parse has no agreement block (not a v3 parse)")
        elif not ag.get("agree"):
            block("parse readings disagree (%s differences): alert only" % ag.get("disagreement_count"))
        if parsed.get("human_check"):
            block("parser asks for a human check")
        dec["_parse_flags"] = [f for f in parsed.get("parse_flags") or [] if f.get("notify")]
    pdate = dt.date.fromisoformat(parsed["service_date"]) if parsed.get("service_date") else None
    dec["service_date"] = pdate or link_date or finfo["date"]
    if owner:
        dec["service_date"] = dec["_date"]["date"]
        dates = {"decided": dec["service_date"]}
    elif item.get("_parts"):   # every PDF of the item: its title, link text and file name must all give one date
        dates = {}
        for it_, p_ in item["_parts"]:
            fi_ = filename_info(it_["url"])
            pd_ = dt.date.fromisoformat(p_["service_date"]) if p_.get("service_date") else None
            for nm, v in (("pdf_title", pd_), ("link_text", it_.get("date")), ("filename", fi_["date"])):
                if v:
                    dates["%s[%s]" % (nm, fi_["base"])] = v
    else:
        dates = {k: v for k, v in (("pdf_title", pdate), ("link_text", link_date), ("filename", finfo["date"])) if v}
    if len(set(dates.values())) > 1:
        block("service date disagreement: %s" % {k: v.isoformat() for k, v in dates.items()})
        dec["hold"] = True   # an alert on the wrong day is worse than a short delay: publish nothing, ask a human
    if not dates:
        block("no service date from title, link text or filename")
        dec.update(mode="alert_only", whole_day=True, window_source="none")
        return dec
    if conf == "fail":
        block("parse confidence=fail: %s" % (parsed.get("errors") or parsed.get("warnings"))[:3])
        dec.update(mode="alert_only", whole_day=True, window_source="none")
        return dec
    if conf != "high":
        block("parse confidence=%s: %s" % (conf, [w for w in parsed.get("warnings", [])][:3]))
    if len(same_date_items) > 1:
        block("%d different PDFs listed for %s: %s" % (len(same_date_items), dec["service_date"],
                                                     [os.path.basename(u) for u in same_date_items]))
        dec["conflict"] = True   # one whole-day alert per date, pointing at the schedules page
    if args.feed_data_folder and args.feed_data_folder != args.static_version:
        block("feedData prodCsvFolder %r != baseline used %r: trip_ids would not match "
              "(refresh the baseline from that folder)" % (args.feed_data_folder, args.static_version))

    date = dec["service_date"]
    S = D.static_trips(g, g.active_services(date))
    P = D.pdf_trips(parsed)
    if owner:   # RailMe keeps a night's trains after midnight in the next date's service (see owner_decision)
        try:
            dec["_S_next"] = D.static_trips(g, g.active_services(date + dt.timedelta(days=1)))
        except (ValueError, KeyError, OverflowError, TypeError) as e:
            dec["_S_next"] = None
            dec["_S_next_error"] = repr(e)
    for d in ("westbound", "eastbound"):
        n = sum(1 for p in P if p["direction"] == d)
        if owner and n == 0 and P:   # owner rule: a direction the PDF has no table for stays exactly as RailMe
            reasons.append("info: the PDF has no %s table: %s left as RailMe" % (d, d))
            continue
        if n < MIN_TRIPS_PER_DIRECTION:
            block("%s: only %d PDF trips" % (d, n))
    recs = D.classify(P, S, args.tol, args.retime_max)
    summ = D.summarize(parsed, g, date, recs, args.tol, args.retime_max, None if args.scope == "band" else official)
    dec["diff"] = {k: summ[k] for k in ("services", "counts", "pdf_trips", "static_trips", "rates", "change_windows",
                                        "highlight_windows")}
    dec["diff"]["highlight_check"] = {k: summ["highlight_check"][k] for k in
                                      ("highlight_mode", "changed_pdf_trips", "highlighted_pdf_trips", "sets_equal")}
    dec["diff"]["highlight_check"]["changed_but_not_highlighted"] = len(summ["highlight_check"]["changed_but_not_highlighted"])
    dec["diff"]["highlight_check"]["highlighted_but_unchanged"] = len(summ["highlight_check"]["highlighted_but_unchanged"])
    dec["diff"]["baseline_issues"] = summ["baseline_issues"]
    dec["_recs"] = recs
    dec["_S"] = S
    present = {p["direction"] for p in P}
    if owner:
        # exact equality: classify() calls trips within --tol (1 min) 'unchanged', but PATCO specials often move
        # highlighted trains by exactly 1 minute; the owner rule publishes those (publish tolerance 0)
        changed = [r for r in recs if (r["cls"] != "unchanged" or r["max_delta"] > 0)
                   and (not P or r["direction"] in present)]
    else:
        changed = [r for r in recs if r["cls"] != "unchanged"]
    if not changed:
        dec["mode"] = "skip"
        reasons.append("PDF identical to the baseline GTFS for this date (every printed time equal): nothing to publish"
                       if owner else "PDF identical to the baseline GTFS for this date: nothing to publish")
        return dec
    if args.scope == "band":
        if getattr(args, "owner_rule", False):
            return owner_decision(dec, parsed, P, S, recs, args, tu_ok)
        return band_decision(dec, parsed, P, S, recs, args, tu_ok)

    # official cross-check (agreement of PDF with PATCO's own GTFS for that date)
    if official is not None:
        OS = D.static_trips(official, official.active_services(date))
        orecs = D.classify(P, OS, args.tol, args.retime_max)
        agree = sum(1 for r in orecs if r["cls"] == "unchanged")
        dec["official_agreement"] = {"services": sorted(official.active_services(date)), "unchanged": agree,
                                     "pdf_trips": len(P), "rate": round(agree / len(P), 3) if P else None}
    else:
        dec["official_agreement"] = None
    hc = summ["highlight_check"]
    timetable = D.timetable_tables(args._timetable, date) if args._timetable else {}
    refs_pdf = [(os.path.basename(x.get("source_file") or "?"), D.pdf_trips(x)) for x in args._reference_parsed
                if x.get("source_file") != parsed.get("source_file") or x.get("service_date") != parsed.get("service_date")]
    sc = D.scope_analysis(parsed, P, S, recs, g, date, official, timetable, args.scope, args.publish_tol,
                          holiday=cause_for(finfo, parsed) == rt.Alert.HOLIDAY, reference_pdfs=refs_pdf)
    dec["scope"] = {k: v for k, v in sc.items() if k != "findings"}
    dec["findings"] = sc["findings"]
    scoped_partial = sc["class"] == "partial_band" and args.scope == "highlight"
    if not S:
        oa = dec["official_agreement"]
        if not oa or (oa["rate"] or 0) < MIN_OFFICIAL_AGREEMENT:
            block("baseline has no service on %s and PATCO's GTFS does not confirm the PDF (%s)" % (date, oa))
        else:
            reasons.append("baseline has no service on %s; PDF confirmed by PATCO GTFS %s (%d/%d)" %
                           (date, oa["services"], oa["unchanged"], oa["pdf_trips"]))
    elif summ["rates"]["static_kept"] is not None and summ["rates"]["static_kept"] < MIN_BASELINE_KEPT \
            and not scoped_partial:   # partial bands in highlight scope: the outside-band check decides instead
        block("only %.0f%% of baseline trips kept: wrong day type/baseline?" % (100 * summ["rates"]["static_kept"]))
    # no separate "changed but not highlighted" / "removed outside highlight windows" gates: the scope analysis covers
    # both (band scopes include deletions next to a band, and every outside-band difference gets a verdict)
    if sc["publish"] == "none":
        block("wholesale base swap suspected (%s): TripUpdates withheld" % ", ".join(sc["swap"]["fired"]))
        dec["whole_day"] = True
    elif sc["publish"] == "in_band_only":
        reasons.append("pdf_base_mismatch: %d unexplained outside-band differences (%s); publishing the %d in-band "
                       "changes only, static schedule kept outside the bands" %
                       (sc["out_of_band_unexplained"], sc["out_of_band_verdicts"], sc["in_band_changes"]))
        dec["_publish_filter"] = True
    elif sc["class"] == "partial_band" and sc["out_of_band_diffs"]:
        reasons.append("outside-band differences all explained: %s" % sc["out_of_band_verdicts"])
    if summ["baseline_issues"] and not dec.get("_publish_filter"):
        reasons.append("%d baseline-GTFS discrepancies (published as corrections, excluded from alert window): %s"
                       % (len(summ["baseline_issues"]),
                          [(b["cls"], b["direction"], b.get("pdf_first") or b.get("static_first"),
                            b.get("static_trip_id")) for b in summ["baseline_issues"]]))
    oa = dec["official_agreement"]
    if oa and any(s not in ("194 Weekday", "194 Saturday", "194 Sunday") for s in oa["services"]) \
            and (oa["rate"] or 0) < 1.0:
        reasons.append("PDF differs from PATCO GTFS special service %s on %d trips (PDF used)" %
                       (oa["services"], oa["pdf_trips"] - oa["unchanged"]))

    # alert windows: PATCO's own highlight bands when they are a consistent upper bound, else the GTFS diff
    hw = {d: [(w["start"], w["end"]) for w in ws] for d, ws in D.highlight_windows(parsed).items()}
    cw = {d: [(w["start"], w["end"]) for w in ws] for d, ws in D.change_windows(recs).items()}
    if dec.get("_publish_filter"):
        # in-band only: one window per band, tightened to the span of that band's published changes
        wins = {"westbound": [], "eastbound": []}
        for d in wins:
            byb = {}
            for r in recs:
                if r["direction"] == d and r.get("in_scope") and r.get("publishes"):
                    a_, b_ = D._span(r)
                    lo_, hi_ = byb.get(r["band"], (a_, b_))
                    byb[r["band"]] = (min(lo_, a_), max(hi_, b_))
            wins[d] = [byb[k] for k in sorted(byb)]
        dec["windows"], dec["window_source"] = wins, "pdf_highlight_scoped"
    elif hc["highlight_mode"] == "partial" and not hc["changed_but_not_highlighted"]:
        dec["windows"], dec["window_source"] = hw, "pdf_highlight"
    else:
        dec["windows"], dec["window_source"] = cw, "gtfs_diff"
    allw = [w for ws in dec["windows"].values() for w in ws]
    if not allw:
        dec["windows"], dec["window_source"] = cw, "gtfs_diff"
        allw = [w for ws in cw.values() for w in ws]
    if allw and max(b for _, b in allw) - min(a for a, _ in allw) >= WHOLE_DAY_SPAN_MIN:
        dec["whole_day"] = True
    if dec.get("conflict"):
        dec["whole_day"] = True
    dec["mode"] = "trip_updates" if (tu_ok and not args.alerts_only) else "alert_only"
    if args.alerts_only:
        reasons.append("--alerts-only")
    return dec


def band_decision(dec, parsed, P, S, recs, args, tu_ok):
    """--scope band (also --policy v3i / v3i_guard): no reference data, no base/swap checks, no MIN_BASELINE gate.
    Parse, date, folder and per-direction-count gates have already run in evaluate_item (tu_ok)."""
    reasons = dec["reasons"]
    sc = D.band_analysis(parsed, P, S, recs, args._band_cap, args.band_classify, args.publish_tol,
                         colour_agnostic=args.band_colour_agnostic, require_full_row=args.band_require_full_row,
                         base_match_min=args.band_base_match_min)
    dec["scope"] = {k: v for k, v in sc.items() if k != "findings"}
    dec["findings"] = sc["findings"]
    dec["official_agreement"] = None
    cw = {d: [(w["start"], w["end"]) for w in ws] for d, ws in D.change_windows(recs).items()}
    if sc["publish"] == "in_band_only":
        dec["_publish_filter"] = True
        nb = sum(len(bl) for bl in sc["bands"].values())
        reasons.append("band scope, partial highlight: PDF used inside %d band window(s) (%d changes), RailMe static "
                       "kept outside" % (nb, sc["in_band_changes"]))
        sd = sc["static_drift"]
        if sd["pdf_rows_differ"] or sd["static_trips_without_row"]:
            reasons.append("info: outside the band windows %d non-highlighted rows differ from RailMe static and %d "
                           "RailMe trips have no PDF row (not published)" % (sd["pdf_rows_differ"],
                                                                            sd["static_trips_without_row"]))
        # one alert window per band: PATCO's highlighted rows plus the changes published in that band's window
        wins = {"westbound": [], "eastbound": []}
        for d in wins:
            byb = {}
            for r in recs:
                if r["direction"] == d and r.get("in_scope"):
                    a_, b_ = D._span(r)
                    lo_, hi_ = byb.get(r["band"], (a_, b_))
                    byb[r["band"]] = (min(lo_, a_), max(hi_, b_))
            wins[d] = [byb[k] for k in sorted(byb)]
        dec["windows"], dec["window_source"] = wins, "band"
    else:
        reasons.append("band scope, %s: whole PDF used (%d changes)" % (sc["class"], sc["whole_pdf_changes"]))
        dec["windows"], dec["window_source"] = cw, "gtfs_diff"
    allw = [w for ws in dec["windows"].values() for w in ws]
    if not allw:
        dec["windows"], dec["window_source"] = cw, "gtfs_diff"
        allw = [w for ws in cw.values() for w in ws]
    if allw and max(b for _, b in allw) - min(a for a, _ in allw) >= WHOLE_DAY_SPAN_MIN:
        dec["whole_day"] = True
    if dec.get("conflict"):
        dec["whole_day"] = True
    dec["mode"] = "trip_updates" if (tu_ok and not args.alerts_only) else "alert_only"
    if args.alerts_only:
        reasons.append("--alerts-only")
    return dec


def owner_decision(dec, parsed, P, S, recs, args, tu_ok):
    """--policy owner (docs/POLICY_OWNER.md; the analysis is patco_special_diff.owner_analysis).

    RailMe has no trip on the date, or no row is fully highlighted -> the whole PDF, whole-day alert. Otherwise each
    highlighted block replaces the RailMe trips between its neighbouring non-highlighted rows (the neighbours' own
    RailMe trains are kept). One alert window per block runs from the block's first departure to its last arrival. On
    a side with no neighbouring row it is extended over the RailMe trains the block deletes there, and it is widened
    over every RailMe train the block deletes that would otherwise run entirely outside it. A hard self-check
    (D.owner_alert_coverage) then turns the item into a whole-day alert only, with a notification, if a deleted train
    is still outside every alert window.

    Whole-day alert only (no trip updates) also when the tables cannot be merged (e.g. tables of one direction print
    different dates), when the block boundaries are uncertain, or when published rows after midnight clash with the
    next date's RailMe service (or that service cannot be read). A PDF with one direction only: the other direction
    stays RailMe, and a whole-day alert names the printed direction (whole_day_direction).
    Parse, date, folder and per-direction-count gates have already run in evaluate_item (tu_ok). TripUpdates are
    always DELETED + NEW (--retimed-as is not used)."""
    reasons = dec["reasons"]
    sc = D.owner_analysis(parsed, P, S, recs, args.publish_tol)
    blocks = sc.pop("_blocks", None)
    dec["scope"] = {k: v for k, v in sc.items() if k != "findings"}
    dec["findings"] = list(sc["findings"])
    dec["official_agreement"] = None
    dec["_owner"] = True
    present = sc.get("present_directions") or sorted({p["direction"] for p in P})
    if sc.get("merge_blocked"):
        tu_ok = False
        dec["whole_day"] = True
        if sc.get("table_date_conflicts"):
            reasons.append("owner rule: tables of one direction print different dates or weekdays (%s): not merged, "
                           "alert only" % "; ".join("%s %s" % (c["direction"], c["tables"])
                                                   for c in sc.get("table_date_conflicts") or []))
        if sc.get("duplicate_row_ids"):
            reasons.append("owner rule: row ids occur twice in one printed table (%s): alert only"
                           % sc["duplicate_row_ids"][:5])
        if sc.get("tables_after_midnight"):
            reasons.append("owner rule: a later table starts just after midnight (%s): alert only" % "; ".join(
                "%s %s-%s" % (x["direction"], x["first_table_ends"], x["next_table_starts"])
                for x in sc["tables_after_midnight"]))
    if sc.get("order_uncertain"):   # the block boundaries, and so the windows, cannot be trusted
        tu_ok = False
        dec["whole_day"] = True
        # order_uncertain_why: e.g. keys going backwards next to a block, a key correction that moves a row past its
        # neighbour, a neighbour with the block row's key, two highlighted copies of one train at a table join
        reasons.append("owner rule: %s: block boundaries uncertain, alert only" % "; ".join(
            sc.get("order_uncertain_why") or ["first-station keys go backwards in a direction with a highlighted block"]))
    # a published row departing at/after 24:00 replaces trains that RailMe keeps in the NEXT date's service
    # (Friday-night owls are in Saturday's service, 00:00-03:xx). The owner rule only edits this date's service, so
    # such a row would run next to the RailMe owl it replaces. Next date's RailMe service has a train of that
    # direction by the row's last time (minus 24 h), or that service is unknown -> alert only + notification.
    S_next = dec.pop("_S_next", None)
    late = sorted((r["pdf"] for r in recs if r.get("owner_act") in ("add", "del_add") and r["pdf"] is not None
                   and r["pdf"]["first"] >= 24 * 60), key=lambda p: (p["direction"], p["first"]))
    if late:
        clash = []
        for d in sorted({p["direction"] for p in late}):
            lim = max(p["last"] for p in late if p["direction"] == d) - 24 * 60
            clash += [s for s in (S_next or []) if s["direction"] == d and s["first"] <= lim]
        if S_next is None or clash:
            tu_ok = False
            dec["whole_day"] = True
            what = ("the next date's RailMe service could not be read (%s)" % dec.get("_S_next_error")
                    if S_next is None else "the next date's RailMe service has %d train(s) of that direction in "
                    "that time (%s)" % (len(clash), ", ".join("%s %s" % (s["direction"][0].upper(),
                                                                        D.fmt_min(s["first"] + 24 * 60))
                                                             for s in sorted(clash, key=lambda s: (s["direction"],
                                                                                                    s["first"]))[:6])))
            msg = "%d published row(s) depart at or after midnight (%s) and %s, which this date's trip updates " \
                  "cannot delete" % (len(late), ", ".join("%s %s" % (p["direction"][0].upper(), D.fmt_min(p["first"]))
                                                          for p in late[:6]), what)
            reasons.append("owner rule: %s: alert only" % msg)
            dec["scope"]["after_midnight_rows"] = [{"direction": p["direction"], "row": p["row"],
                                                    "first": D.fmt_min(p["first"])} for p in late]
            dec["findings"].append({"kind": "owner_rows_after_midnight", "severity": "warning", "notify": True,
                                    "summary": msg + "; alert only, no trip updates",
                                    "action": "check the PDF's trains after midnight against RailMe's next-day "
                                              "service"})
    if sc["publish"] == "all":
        reasons.append("owner rule, %s: whole PDF used (%d RailMe trips deleted, %d PDF trips added, %d identical "
                       "left alone)" % (sc["class"], sc["railme_deleted"], sc["pdf_added"], sc["left_alone"]))
        dec["windows"], dec["window_source"] = {"westbound": [], "eastbound": []}, "whole_day"
        dec["whole_day"] = True
    else:
        nb = sum(len(bl) for bl in blocks.values())
        reasons.append("owner rule, %s: %d highlighted block(s) replace the RailMe trips between their neighbouring "
                       "non-highlighted rows (%d RailMe trips deleted, %d PDF trips added, %d identical left alone)"
                       % (sc["class"], nb, sc["railme_deleted"], sc["pdf_added"], sc["left_alone"]))
        nbh = sc.get("neighbours") or {}
        if nbh.get("nearest") or nbh.get("unpaired"):
            reasons.append("info: neighbour rows paired by nearest train %s, unpaired %s" % (
                [(x["direction"][0].upper(), x["row"], x["delta_min"]) for x in nbh.get("nearest") or []],
                [(x["direction"][0].upper(), x["row"]) for x in nbh.get("unpaired") or []]))
        sd = sc.get("static_drift") or {}
        if sd.get("pdf_rows_differ") or sd.get("static_trips_without_row"):
            reasons.append("info: outside the block windows %d non-highlighted rows differ from RailMe static and %d "
                           "RailMe trips have no PDF row (not published)" % (sd["pdf_rows_differ"],
                                                                            sd["static_trips_without_row"]))
        # one alert window per block: first highlighted departure .. last highlighted arrival; a block with no
        # non-highlighted row before (after) it - table start (end): later start / early end of service - also
        # covers the RailMe trains it deletes there. Inside a table, a deleted RailMe train that would run entirely
        # before (after) the window moves its start (end) to that train's departure (arrival), so that every train the
        # feed deletes runs at least partly inside the alert window (the alert-coverage invariant).
        widened = []

        def block_window(d, b):
            a, z = b["_first"], b["_last"]
            if b["prev"] is None and b.get("_del_first") is not None:
                a = min(a, b["_del_first"])
            if b["next"] is None and b.get("_del_last") is not None:
                z = max(z, b["_del_last"])
            a0, z0 = a, z
            for f_, l_, _tid in b.get("_del_spans") or []:
                if l_ < a0:
                    a = min(a, f_)
                elif f_ > z0:
                    z = max(z, l_)
            if (a, z) != (a0, z0):
                widened.append("%s rows %s: %s-%s -> %s-%s" % (d[0].upper(), b["rows"], D.fmt_min(a0), D.fmt_min(z0),
                                                              D.fmt_min(a), D.fmt_min(z)))
            return (a, z)
        dec["windows"] = {d: [block_window(d, b) for b in blocks.get(d, [])] for d in ("westbound", "eastbound")}
        if widened:
            reasons.append("owner rule: alert window widened over deleted RailMe trains that ran outside it: %s"
                           % "; ".join(widened))
        dec["window_source"] = "owner_block"
        allw = [w for ws in dec["windows"].values() for w in ws]
        if allw and max(b for _, b in allw) - min(a for a, _ in allw) >= WHOLE_DAY_SPAN_MIN:
            dec["whole_day"] = True
    # hard self-check of the alert-coverage invariant: every RailMe train the feed deletes must run at least partly
    # inside an alert window of its direction (a whole-day alert covers the day; its end also covers the last deleted
    # RailMe arrival, see build_alert). Violated -> no trip updates, whole-day alert, notification.
    deleted = sorted((r["static"] for r in recs if r.get("owner_act") in ("del", "del_add")),
                     key=lambda s: (s["direction"], s["first"], s["trip_id"]))
    dec["_owner_del_last"] = max((s["last"] for s in deleted), default=None)
    bad = D.owner_alert_coverage(dec["windows"], deleted, dec.get("whole_day"))
    if bad:
        tu_ok = False
        dec["whole_day"] = True
        msg = "%d deleted RailMe train(s) outside every alert window: %s" % (len(bad), ", ".join(
            "%s %s-%s (%s)" % (s["direction"][0].upper(), D.fmt_min(s["first"]), D.fmt_min(s["last"]), s["trip_id"])
            for s in bad[:10]))
        reasons.append("owner rule self-check failed: %s; no trip updates, whole-day alert" % msg)
        dec["findings"].append({"kind": "owner_alert_coverage_violation", "severity": "error", "notify": True,
                                "summary": msg + "; trip updates withheld, whole-day alert published",
                                "action": "builder bug: check the owner-rule windows for this PDF"})
    if dec.get("conflict"):
        dec["whole_day"] = True
    if dec.get("whole_day") and len(present) == 1 and not dec.get("conflict"):
        dec["whole_day_direction"] = present[0]
    dec["mode"] = "trip_updates" if (tu_ok and not args.alerts_only) else "alert_only"
    if args.alerts_only:
        reasons.append("--alerts-only")
    return dec


# ------------------------------------------------------------------------------------------ split_by_direction pairs
_CONF_RANK = {"high": 0, "review": 1, "fail": 2}


def doc_directions(parsed):
    """Directions that have at least one table with trips in a parse."""
    return sorted({Dd["direction"] for Dd in (parsed or {}).get("directions") or [] if Dd.get("trips")})


def merge_parsed_pair(parsed_a, parsed_b):
    """Discovery's split_by_direction: one parse with only westbound tables and one with only eastbound tables ->
    one logical parse (westbound tables first, as in a PATCO PDF; argument order does not matter). Parse gates are
    combined so that either PDF failing fails the pair: agreement (all readings agree), human_check (any), confidence
    (the worse one), parse_flags/warnings/errors/legends (concatenated). Returns (merged, None), or (None, reason) when
    the two parses are not one-direction each with different directions (same direction in both: not a split)."""
    da, db = doc_directions(parsed_a), doc_directions(parsed_b)
    if len(da) != 1 or len(db) != 1 or da == db:
        return None, "not a split_by_direction pair (directions %s / %s)" % (da, db)
    wb, eb = (parsed_a, parsed_b) if da == ["westbound"] else (parsed_b, parsed_a)
    parts = (wb, eb)
    ags = [p.get("agreement") for p in parts if p.get("agreement") is not None]
    conf = max((p.get("confidence") for p in parts), key=lambda c: _CONF_RANK.get(c, 1))
    sd = [p.get("service_date") for p in parts]
    m = {"source_file": " + ".join(str(p.get("source_file")) for p in parts),
         "title": " + ".join(str(p.get("title")) for p in parts),
         "service_date": sd[0] or sd[1],
         "confidence": conf,
         "agreement": None if not ags else {"agree": all(bool(a.get("agree")) for a in ags),
                                            "disagreement_count": sum(int(a.get("disagreement_count") or 0)
                                                                      for a in ags)},
         "human_check": any(bool(p.get("human_check")) for p in parts),
         "parse_flags": [f for p in parts for f in p.get("parse_flags") or []],
         "warnings": [w for p in parts for w in p.get("warnings") or []],
         "errors": [e for p in parts for e in p.get("errors") or []],
         "legends": [lg for p in parts for lg in p.get("legends") or []],
         "highlight_summary": {"colours": [c for p in parts for c in (p.get("highlight_summary") or {}).get("colours")
                                           or []]},
         "highlight_windows": [w for p in parts for w in p.get("highlight_windows") or []],
         "directions": [Dd for p in parts for Dd in p.get("directions") or []],
         "split_parts": [{"source_file": p.get("source_file"), "service_date": p.get("service_date"),
                          "directions": doc_directions(p)} for p in parts]}
    return m, None


def split_pair_item(items, parsed_docs):
    """One logical item for a date listed with two PDFs that split the day by direction (one westbound-only, one
    eastbound-only; discovery status split_by_direction). Returns (item, parsed) to pass to evaluate_item (with
    same_date_items=[item["url"]]), or (None, reason) when the pair is not complementary: the caller then treats the
    date as a conflict (whole-day alert, alert only). The item's alert links to the schedules page (two PDFs); its
    file base is 'A.pdf + B.pdf' (finding keys use 'split_by_direction' instead, see collect_findings)."""
    if len(items) != 2 or len(parsed_docs) != 2 or any(p is None for p in parsed_docs):
        return None, "split pair needs two parsed PDFs"
    merged, why = merge_parsed_pair(parsed_docs[0], parsed_docs[1])
    if merged is None:
        return None, why
    order = [0, 1] if doc_directions(parsed_docs[0]) == ["westbound"] else [1, 0]
    its = [items[i] for i in order]
    infos = [filename_info(it["url"]) for it in its]
    fdates = sorted({i["date"] for i in infos if i["date"]})
    finfo = {"base": " + ".join(i["base"] for i in infos), "date": fdates[0] if len(fdates) == 1 else None,
             "tw": any(i["tw"] for i in infos), "label": "+".join(i["label"] for i in infos if i["label"]) or None,
             "rev": None}
    item = {"url": its[0]["url"], "urls": [it["url"] for it in its],
            "link_text": " + ".join(it["link_text"] for it in its if it.get("link_text")) or None,
            "date": next((it["date"] for it in its if it.get("date")), None),
            "label": " + ".join(it["label"] for it in its if it.get("label")) or None,
            "_file": finfo, "_parts": [(it, parsed_docs[i]) for it, i in zip(its, order)]}
    return item, merged


def owner_units(loaded):
    """--policy owner: the (item, parsed) units to evaluate, in listing order. A date listed with exactly two PDFs that
    split the day by direction becomes one unit (split_pair_item); every other item is its own unit, so several PDFs
    for one date that do not split by direction stay a conflict (one whole-day alert, alert only)."""
    by = {}
    for i, (it, _p) in enumerate(loaded):
        by.setdefault(it.get("date") or filename_info(it["url"])["date"], []).append(i)
    merged_at, skip = {}, set()
    for d_ in sorted(by, key=str):
        idx = by[d_]
        if d_ is None or len(idx) != 2:
            continue
        u, merged = split_pair_item([loaded[i][0] for i in idx], [loaded[i][1] for i in idx])
        if u is not None:
            merged_at[idx[0]] = (u, merged)
            skip.add(idx[1])
    return [merged_at[i] if i in merged_at else x for i, x in enumerate(loaded) if i not in skip]


# ------------------------------------------------------------------------------------------ discovery hand-off
HANDOFF_SCHEMA = "patco-discovery-handoff-1"


def _disc_item(f, sd):
    """A discovery publish entry -> the builder's item dict (date = discovery's decided service date)."""
    return {"url": f["url"], "link_text": f.get("link_text"), "date": sd, "label": f.get("label"),
            "_date_decision": f.get("date"), "_disc": f}


def alert_only_decision(item, sd, reasons, conflict=False, whole_dir=None, finding=None):
    """A whole-day, alert-only decision with no parse (discovery said alert only, or the parse is missing).
    Same keys as evaluate_item's decisions; the alert uses the 'not reflected in RailMe' wording."""
    finfo = item.get("_file") or filename_info(item["url"])
    dec = {"url": item["url"], "link_text": item.get("link_text"), "label": item.get("label"), "service_date": sd,
           "mode": "alert_only", "reasons": list(reasons), "human_check": False, "window_source": "none",
           "windows": {}, "whole_day": True, "diff": None, "confidence": None, "file": finfo, "_owner": True,
           "findings": [finding] if finding else []}
    if item.get("_parts") or item.get("urls"):
        dec["split_pair"] = True
        dec["urls"] = list(item.get("urls") or [])
    if conflict:
        dec["conflict"] = True
    if whole_dir:
        dec["whole_day_direction"] = whole_dir
    return dec


def discovery_units(res, parsed_of):
    """discover_result.json (schema patco-discovery-handoff-1, docs/DISCOVERY.md) -> the units to build, in
    publish_by_date order: ("pdf", item, parsed) to evaluate with the owner rule, or ("alert", decision) for a
    ready-made whole-day alert-only decision. parsed_of(url) returns the parse dict or None.
      multiple_documents                  -> one whole-day alert for the date (links to the schedules page)
      split_by_direction, both files usable -> one logical item (split_pair_item: EB + WB PDFs merged); if the
                                             parses do not split the day, one whole-day alert + notification
      split_by_direction, otherwise       -> per file: a usable file gets the owner rule for its own direction (the
                                             other direction stays RailMe); an alert-only file gets a whole-day
                                             alert naming its direction
      single                              -> the file (owner rule), or a whole-day alert when alert only
    A file is usable when discovery allows trip updates for it and its parse is available; a file discovery allows
    but whose parse is missing is evaluated without a parse (evaluate_item: alert only + human check)."""
    units = []
    for day in res.get("publish_by_date") or []:
        sd = dt.date.fromisoformat(day["service_date"])
        grp = day.get("group") or {}
        files = day.get("files") or []
        if not files:
            continue
        why_ao = lambda f: "discovery: alert only (%s)" % (f.get("alert_only_reason") or f.get("status"))  # noqa: E731
        if grp.get("status") == "multiple_documents":
            it = _disc_item(files[0], sd)
            it["link_text"] = " + ".join(f["link_text"] for f in files if f.get("link_text")) or None
            units.append(("alert", alert_only_decision(
                it, sd, ["discovery: %d different documents listed for %s (%s): one whole-day alert, alert only" % (
                    len(files), sd, ", ".join(filename_info(f["url"])["base"] for f in files))], conflict=True)))
            continue
        if grp.get("status") == "split_by_direction" and len(files) == 2:
            its = [_disc_item(f, sd) for f in files]
            pds = [parsed_of(f["url"]) if f.get("trip_updates_allowed") else None for f in files]
            if all(f.get("trip_updates_allowed") for f in files) and all(p is not None for p in pds):
                u, merged = split_pair_item(its, pds)
                if u is not None:
                    units.append(("pdf", u, merged))
                    continue
                units.append(("alert", alert_only_decision(
                    dict(its[0], link_text=" + ".join(f["link_text"] for f in files if f.get("link_text")) or None),
                    sd, ["discovery split_by_direction, but the parses do not split the day (%s): one whole-day "
                         "alert, alert only" % merged], conflict=True,
                    finding={"kind": "split_pair_not_complementary", "severity": "warning", "notify": True,
                             "summary": "%s: %s" % (" + ".join(filename_info(f["url"])["base"] for f in files),
                                                    merged)})))
                continue
            for f, it, p in zip(files, its, pds):
                dirs = f.get("directions") or []
                if f.get("trip_updates_allowed"):
                    units.append(("pdf", it, p))
                else:
                    units.append(("alert", alert_only_decision(it, sd, [why_ao(f)],
                                                               whole_dir=dirs[0] if len(dirs) == 1 else None)))
            continue
        for f in files:   # single (or an unexpected group shape: every file on its own)
            it = _disc_item(f, sd)
            if f.get("trip_updates_allowed"):
                units.append(("pdf", it, parsed_of(f["url"])))
            else:
                units.append(("alert", alert_only_decision(it, sd, [why_ao(f)])))
    return units


# ------------------------------------------------------------------------------------------ protobuf
def build_alert(feed, dec, args, now_ts, reflected=None, record=True):
    """Add the alert entity of one decision to feed. Returns (entity, None), or (None, reason) when it has expired.
    reflected: may the text leave out "that is not reflected in RailMe"? main() passes True only when this date's trip
    updates are actually in the same output. None falls back to --reflected-text and mode == "trip_updates", which
    does not know about --tu-horizon-days or failed builds; main() always passes a value.
    record=False: do not write dec["alert"] (used for the second, plain-wording copy)."""
    if reflected is None:
        reflected = args.reflected_text and dec["mode"] == "trip_updates"
    date = dec["service_date"]
    ymd = date.strftime("%Y%m%d")
    slug = re.sub(r"[^A-Za-z0-9]+", "_", os.path.splitext(dec["file"]["base"])[0]).strip("_")
    win = {d: ws for d, ws in dec["windows"].items() if ws}
    last_trip_arr = None
    if dec.get("_recs"):
        last_trip_arr = max((r["pdf"]["last"] for r in dec["_recs"] if r["pdf"]), default=None)
    if dec.get("_owner") and dec["mode"] == "trip_updates" and dec.get("_owner_del_last") is not None:
        # owner rule (alert coverage): a whole-day alert also lasts until the last deleted RailMe train has arrived
        last_trip_arr = max(last_trip_arr or 0, dec["_owner_del_last"])
    if dec["whole_day"] or not win:
        end_min = max(23 * 60 + 59, last_trip_arr or 0)
        impact = [(0, end_min)]
        whole = True
    else:
        impact = merge_windows([w for ws in win.values() for w in ws])
        whole = False
    periods = [posix_window(date, s_, e_) for s_, e_ in impact]
    comm_end = max(e_ for _, e_ in periods)
    if comm_end < now_ts:
        return None, "expired (communication end %s)" % dt.datetime.fromtimestamp(comm_end, TZ).isoformat()
    eid, k, taken = "PATCO_%s_ALERT_%s" % (ymd, slug), 2, {x.id for x in feed.entity}
    while eid in taken:   # never happens with one alert per PDF/date; guards the unique-id invariant anyway
        eid, k = "PATCO_%s_ALERT_%s_%d" % (ymd, slug, k), k + 1
    e = feed.entity.add(id=eid)
    a = e.alert
    comm = a.communication_period.add()
    if args.lead_hours is not None:
        comm.start = posix_window(date, 0, 0)[0] - int(args.lead_hours * 3600)
    comm.end = comm_end
    for s_, e_ in periods:
        a.impact_period.add(start=s_, end=e_)
    # deprecated active_period: RailMe <= 4.0.x (bindings 0.0.8) only reads this field, as display time
    ap = a.active_period.add()
    if comm.HasField("start"):
        ap.start = comm.start
    ap.end = comm.end
    dirs = [d for d in ("westbound", "eastbound") if win.get(d)]
    wdir = dec.get("whole_day_direction") if whole else None   # owner rule: whole-day alert of a one-direction PDF
    if wdir:
        dirs = [wdir]
    if (whole and not wdir) or len(dirs) != 1:
        a.informed_entity.add(agency_id=args.agency_id)
    else:
        if not args.no_agency_entity_for_directional:
            a.informed_entity.add(agency_id=args.agency_id)   # keeps RailMe's alert dialog (agency-only selector)
        a.informed_entity.add(agency_id=args.agency_id, route_id=args.route_id, direction_id=DIR_ID[dirs[0]])
    a.cause = cause_for(dec["file"], None)
    a.effect = rt.Alert.MODIFIED_SERVICE
    a.severity_level = rt.Alert.WARNING
    header, desc = alert_text(date, win, whole, bool(reflected), whole_dir=wdir)
    a.url.translation.add(text=args.schedules_url if (dec.get("conflict") or dec.get("split_pair")) else dec["url"],
                          language="en")
    a.header_text.translation.add(text=header, language="en")
    a.description_text.translation.add(text=desc, language="en")
    if not record:
        return e, None
    dec["alert"] = {"entity_id": e.id, "header": header, "description": desc,
                    "communication_end": dt.datetime.fromtimestamp(comm_end, TZ).isoformat(),
                    "impact": [(D.fmt_min(s_), D.fmt_min(e_)) for s_, e_ in impact],
                    "informed_entity": [str(text_format.MessageToString(ie, as_one_line=True)) for ie in a.informed_entity]}
    return e, None


def dwell_by_station(trips):
    """Median departure-arrival (s) per station in the baseline (RailMe: 10 s), used for SCHEDULED updates."""
    vals = {}
    for t in trips:
        for s in t["stops"]:
            vals.setdefault(s["station"], []).append(s["dep"] - s["arr"])
    return {k: sorted(v)[len(v) // 2] for k, v in vals.items()}


def build_trip_updates(feed, dec, g, args, now_ts, used_ids):
    """Add the TripUpdates of one decision to feed; returns the counts (also stored in dec["trip_updates"]).
    A removed RailMe trip -> DELETED with its RailMe trip_id (CANCELED with --removed-as canceled); an added PDF row ->
    NEW with every printed stop (NO_DATA, scheduled times only); a retimed trip -> removed + NEW, or SCHEDULED with
    --retimed-as scheduled (not under the owner rule). used_ids holds the NEW trip_ids already taken in this run."""
    date = dec["service_date"]
    ymd = date.strftime("%Y%m%d")
    recs = dec["_recs"]
    S = dec["_S"]
    dwell = dwell_by_station(S)
    headsign = {"westbound": args.headsign_wb, "eastbound": args.headsign_eb}
    shape = {}
    for t in S:
        shape.setdefault(t["direction"], {}).setdefault(t["shape_id"], 0)
        shape[t["direction"]][t["shape_id"]] += 1
    shape = {d: max(c, key=c.get) for d, c in shape.items() if c}
    if not shape:  # baseline empty that day (e.g. 12/25): take shapes from any baseline trip
        for t in g.trips.values():
            d = "westbound" if t.get("direction_id") == "0" else "eastbound"
            shape.setdefault(d, t.get("shape_id"))
    # A NEW trip has no trips.txt row, so its wheelchair accessibility goes in the TripUpdate's VehicleDescriptor. It
    # is copied from RailMe's GTFS when every trip there has the same value (static 1/2 -> WHEELCHAIR_ACCESSIBLE /
    # WHEELCHAIR_INACCESSIBLE; the realtime enum is numbered differently), and left unset otherwise
    static_wheelchair = {t.get("wheelchair_accessible") for t in g.trips.values()}
    wheelchair = None
    if len(static_wheelchair) == 1:
        wheelchair = {"1": rt.VehicleDescriptor.WHEELCHAIR_ACCESSIBLE,
                      "2": rt.VehicleDescriptor.WHEELCHAIR_INACCESSIBLE}.get(static_wheelchair.pop())
    stats = {"deleted": 0, "canceled": 0, "new": 0, "scheduled": 0, "expired": 0, "stop_time_updates": 0}
    rel_removed = rt.TripDescriptor.CANCELED if args.removed_as == "canceled" else rt.TripDescriptor.DELETED
    ents = []
    nonmono = {(f.get("direction"), f.get("table"), f.get("row")) for f in dec.get("_parse_flags") or []
               if f.get("kind") == "nonmonotonic_trip"}
    # RailMe lists the whole day (past trips included, ScheduleScreen.kt ScheduleList scrolls to the next one), so by
    # default a date's TripUpdates are kept until the whole service day is over: dropping one finished trip at a time
    # would make deleted past trips reappear (and added past trips vanish) and would change the feed every hour.
    day_end = max([r["pdf"]["last"] for r in recs if r["pdf"]] + [r["static"]["last"] for r in recs if r["static"]]
                  + [0])

    def expired(*trips):
        # with --expire trip, the latest time any stop of the trips can be: a row printed with a typo in the hour
        # the clocks skip can have its latest time at a stop before its last
        a, z = (day_end, day_end) if args.expire == "date" else (min(t["first"] for t in trips),
                                                                  max(t["last"] for t in trips))
        return posix_window(date, a, z)[1] + TU_GRACE_MIN * 60 < now_ts

    def removed_entity(s, why):
        if expired(s):
            stats["expired"] += 1
            return
        for tid in s["trip_ids"]:
            ents.append((0, s["first"], "PATCO_%s_DEL_%s" % (ymd, re.sub(r"\W+", "_", tid)), "removed",
                         {"trip_id": tid, "direction": s["direction"], "why": why}))

    def new_entity(p, why):
        if expired(p):
            stats["expired"] += 1
            return
        base = "PATCO_SPECIAL_%s_%s_%02d%02d" % (ymd, DIR_LETTER[p["direction"]], p["first"] // 60, p["first"] % 60)
        tid, k = base, 2
        while tid in used_ids or tid in g.trips:
            tid, k = "%s_%d" % (base, k), k + 1
        used_ids.add(tid)
        if (p["direction"], p.get("table"), p["row"]) in nonmono:
            dec.setdefault("printed_as_given_trip_ids", []).append(tid)
        ents.append((1, p["first"], tid, "new", {"trip_id": tid, "pdf": p, "why": why}))

    def scheduled_entity(r):
        s, p = r["static"], r["pdf"]
        if not p["served"] <= s["served"]:
            return False  # PDF serves a stop the static trip does not: cannot add stops to a SCHEDULED trip
        if expired(p, s):
            stats["expired"] += 1
            return True
        ents.append((0, s["first"], "PATCO_%s_RETIME_%s" % (ymd, s["trip_id"]), "scheduled",
                     {"trip_id": s["trip_id"], "static": s, "pdf": p}))
        return True

    for r in recs:
        if dec.get("_owner"):   # --policy owner: the delete-then-add plan of owner_analysis, always DELETED + NEW
            act = r.get("owner_act")
            if act == "del_add" and r["cls"] == "unchanged":
                stats["minute_corrections"] = stats.get("minute_corrections", 0) + 1
            if act in ("del", "del_add"):
                removed_entity(r["static"], "owner_window")
            if act in ("add", "del_add"):
                new_entity(r["pdf"], "owner_block")
            continue
        if dec.get("_publish_filter") and not r.get("in_scope"):
            continue   # pdf_base_mismatch: outside the band scopes the static schedule stays as it is
        if r["cls"] == "removed":
            removed_entity(r["static"], "removed")
        elif r["cls"] == "added":
            new_entity(r["pdf"], "added")
        elif r["cls"] == "retimed" or (r["cls"] == "unchanged" and r["max_delta"] > args.publish_tol):
            if r["cls"] == "unchanged":
                stats["minute_corrections"] = stats.get("minute_corrections", 0) + 1
            if args.retimed_as == "scheduled" and scheduled_entity(r):
                continue
            removed_entity(r["static"], "retimed")
            new_entity(r["pdf"], "retimed")
    ents.sort(key=lambda x: (x[0], x[1], x[2]))
    for _, _, eid, kind, info in ents:
        e = feed.entity.add(id=eid if kind != "new" else info["trip_id"])
        tu = e.trip_update
        td = tu.trip
        if kind == "removed":
            st = g.trips[info["trip_id"]]
            td.trip_id = info["trip_id"]
            td.route_id = st["route_id"]
            td.direction_id = int(st["direction_id"])
            td.start_date = ymd
            td.schedule_relationship = rel_removed
            stats["deleted" if rel_removed == rt.TripDescriptor.DELETED else "canceled"] += 1
        elif kind == "new":
            p = info["pdf"]
            td.trip_id = info["trip_id"]
            td.route_id = args.route_id
            td.direction_id = DIR_ID[p["direction"]]
            td.schedule_relationship = rt.TripDescriptor.NEW
            tu.trip_properties.trip_headsign = headsign[p["direction"]]
            if shape.get(p["direction"]):
                tu.trip_properties.shape_id = shape[p["direction"]]
            if wheelchair is not None:
                tu.vehicle.wheelchair_accessible = wheelchair
            times = train_times(date, p)
            for seq, station in enumerate(D.ORDER[p["direction"]], start=1):
                if station not in p["times"]:
                    continue  # skipped (arrow) or absent column: the NEW trip does not visit it
                t = times[station]
                # The PDF gives the schedule, not a prediction: every stop is NO_DATA, with its scheduled times only
                # (time and delay are forbidden then; NO_DATA must be on every stop, since each has its own update)
                stu = tu.stop_time_update.add(stop_sequence=seq, stop_id=g.stop_of_station[station],
                                              schedule_relationship=rt.TripUpdate.StopTimeUpdate.NO_DATA)
                stu.arrival.scheduled_time = t
                stu.departure.scheduled_time = t
                stats["stop_time_updates"] += 1
            # A train with a stop before the date's GTFS service day begins (before 1:00 on the Sunday the clocks go
            # back) is on the day before, after 24:00, since GTFS times can't be negative (and RailMe would not show it)
            first = tu.stop_time_update[0].departure.scheduled_time
            start = date if min(times.values()) >= service_base(date) else date - dt.timedelta(days=1)
            td.start_date = start.strftime("%Y%m%d")
            td.start_time = hhmmss(first - service_base(start))
            stats["new"] += 1
        else:  # SCHEDULED retime with absolute times for every stop of the static trip
            s, p = info["static"], info["pdf"]
            td.trip_id = s["trip_id"]
            td.route_id = s["route_id"]
            td.direction_id = int(s["direction_id"])
            td.start_date = ymd
            td.schedule_relationship = rt.TripDescriptor.SCHEDULED
            times = train_times(date, p)
            for stop in s["stops"]:
                stu = tu.stop_time_update.add(stop_sequence=stop["seq"], stop_id=stop["stop_id"])
                if stop["station"] not in p["times"]:
                    stu.schedule_relationship = rt.TripUpdate.StopTimeUpdate.SKIPPED
                else:
                    t = times[stop["station"]]
                    stu.arrival.time = t
                    stu.departure.time = t + dwell.get(stop["station"], 0)  # mirror baseline dep-arr so delay=0 where unchanged
                stats["stop_time_updates"] += 1
            stats["scheduled"] += 1
    dec["trip_updates"] = stats
    return stats


def printed_as_given_finding(flags):
    """parser v3 typo rule: the PDF's own irregularities (duplicate rows, rows out of order, times going backwards)
    are published as printed; one notify finding per PDF so the owner can look at PATCO's PDF."""
    parts, items = [], []
    for f in flags:
        k = f.get("kind")
        if k == "content_warnings_moved":
            continue
        if k == "duplicate_row":
            parts.append("%s printed rows %s identical (first cell %s): collapsed into one" % (
                f.get("direction"), f.get("printed_rows"), f.get("first_cell")))
        elif k == "row_order":
            parts.append("%s printed row(s) %s out of time order: rows sorted, times unchanged" % (
                f.get("direction"), f.get("printed_rows_out_of_order")))
        elif k == "nonmonotonic_trip":
            parts.append("%s row %s: times go backwards (%s), published as printed" % (
                f.get("direction"), f.get("printed_row", f.get("row")), "; ".join(
                    "%s %s, usual %s" % (c.get("station"), c.get("printed"), c.get("profile_time"))
                    for c in f.get("culprits") or [])))
        else:
            parts.append("%s: %s" % (k, f.get("action")))
        items.append({x: f.get(x) for x in ("kind", "direction", "row", "printed_row", "printed_rows", "action")
                      if f.get(x) is not None})
    return {"kind": "pdf_printed_as_given", "severity": "info", "notify": True,
            "summary": "PATCO's PDF has %d irregularit%s, published as printed: %s" % (
                len(parts), "y" if len(parts) == 1 else "ies", "; ".join(parts)),
            "action": "none needed unless PATCO posts a corrected PDF (then it is picked up automatically)",
            "items": items}


def collect_findings(decisions):
    """Flatten per-item findings (only items inside the publishing horizon), add one for items held for a human,
    give each a stable dedupe key (kind:date:pdf) so the hourly job opens/updates one GitHub issue per key."""
    out = []
    for dec in decisions:
        if str(dec.get("published", "")).startswith("outside horizon"):
            continue
        sd = dec["service_date"].isoformat() if dec["service_date"] else None
        base = dec["file"]["base"]
        fl = list(dec.get("findings") or [])
        if dec.get("human_check"):
            fl.append({"kind": "human_check", "severity": "warning", "notify": True,
                       "summary": "; ".join(dec["reasons"])[:500]})
        # a split pair's issue is keyed by its date + group, not by its two file names (which hold spaces and change
        # when one file is revised)
        kp = "split_by_direction" if dec.get("split_pair") else base
        for f in fl:
            o = {"key": "%s:%s:%s" % (f["kind"], sd, safe_key_part(kp)), "service_date": sd, "pdf": base,
                 "url": dec["url"]}
            if kp != base:
                o["key_part"] = kp
            o.update(f)
            out.append(o)
    out.sort(key=lambda f: f["key"])
    seen, uniq = set(), []
    for f in out:
        if f["key"] not in seen:
            seen.add(f["key"])
            uniq.append(f)
    return uniq


def safe_key_part(s):
    """A dedupe-key component without whitespace or '>': the workflow finds an issue by the hidden marker
    '<!-- patco-key: KEY -->', so a key must survive that round trip. Whitespace, '>' and '%' itself are
    percent-encoded."""
    return re.sub(r"[\s>%]", lambda m: "%%%02X" % ord(m.group()), str(s))


def notifications(findings):
    """One GitHub issue per (service date, PDF): stable key, title, body. A human_check that only repeats a
    wholesale_base_swap block is folded into it. A split pair is one issue per date (key part 'split_by_direction');
    key parts are percent-encoded (safe_key_part)."""
    by = {}
    for f in findings:
        if f.get("notify"):
            by.setdefault((f["service_date"], f.get("key_part") or f["pdf"]), []).append(f)
    out = []
    for (sd, pdf), fl in sorted(by.items(), key=lambda kv: (str(kv[0][0]), kv[0][1])):
        kinds = sorted(set(f["kind"] for f in fl))
        if "wholesale_base_swap" in kinds and "human_check" in kinds:
            hc = next(f for f in fl if f["kind"] == "human_check")
            if all(x.startswith("wholesale base swap") or "baseline-GTFS" in x or "PATCO GTFS" in x
                   for x in hc["summary"].split("; ")):
                fl = [f for f in fl if f["kind"] != "human_check"]
                kinds.remove("human_check")
        body = ["PDF: %s" % fl[0]["url"], "Service date: %s" % sd, ""]
        for f in fl:
            body.append("- %s (%s): %s" % (f["kind"], f["severity"], f["summary"]))
            if f.get("action"):
                body.append("  action: %s" % f["action"])
            for smp in (f.get("samples") or [])[:5]:
                body.append("  sample: %s" % json.dumps(smp, sort_keys=True))
            alt = (f.get("alternative_bases") or {}).get("top")
            if alt:
                body.append("  best matching bases outside the bands: %s" % ", ".join(
                    "%s %.1f%%" % (a["candidate"], a["match_pct"]) for a in alt))
        name = fl[0]["pdf"]
        out.append({"key": "patco-special:%s:%s" % (sd, safe_key_part(pdf)),
                    "title": "PATCO %s %s: %s" % (sd, name, ", ".join(kinds)), "kinds": kinds, "body": "\n".join(body)})
    return out


def run_summary(out, findings):
    L = ["# PATCO special-schedule run %s (scope=%s)" % (out["now"], out["settings"]["scope"]), "",
         "| date | pdf | class | base check | publish | mode | published |", "|---|---|---|---|---|---|---|"]
    for d in out["decisions"]:
        sc = d.get("scope") or {}
        L.append("| %s | %s | %s | %s | %s | %s | %s |" % (d["service_date"], d["file"]["base"], sc.get("class", "-"),
                                                          sc.get("base_check", "-"), sc.get("publish", "-"), d["mode"],
                                                          d.get("published")))
    nt = notifications(findings)
    L += ["", "## Notifications (%d GitHub issue(s), one per PDF)" % len(nt), ""]
    L += ["- `%s` %s" % (n["key"], n["title"]) for n in nt]
    L += ["", "## Findings (%d; %d notify)" % (len(findings), sum(1 for f in findings if f.get("notify"))), ""]
    for f in findings:
        L.append("- **%s** `%s` %s: %s" % (f["severity"], f["key"], "(notify)" if f.get("notify") else "", f["summary"]))
    L.append("")
    return "\n".join(L)


def semantic_hash(feed):
    """sha256 of the feed with header.timestamp cleared (deterministic serialization)."""
    f = rt.FeedMessage()
    f.CopyFrom(feed)
    f.header.ClearField("timestamp")
    return hashlib.sha256(f.SerializeToString(deterministic=True)).hexdigest()


def finalize(feed, name, state, now_ts, out_dir):
    """Set header.timestamp and write OUT/<name>.pb (only when its bytes change) plus a .textproto dump.
    Unchanged content (same semantic_hash as state[name]) keeps the previous timestamp; changed content gets
    max(now, previous + 1), so the timestamp never decreases. state[name] is updated in place."""
    h = semantic_hash(feed)
    prev = state.get(name, {})
    if prev.get("hash") == h:
        feed.header.timestamp = prev["timestamp"]
        changed = False
    else:
        feed.header.timestamp = max(now_ts, prev.get("timestamp", 0) + 1)   # never decreases
        changed = True
    state[name] = {"hash": h, "timestamp": feed.header.timestamp}
    data = feed.SerializeToString(deterministic=True)
    path = os.path.join(out_dir, name + ".pb")
    old = open(path, "rb").read() if os.path.exists(path) else None
    if old != data:
        with open(path, "wb") as f:
            f.write(data)
    with open(os.path.join(out_dir, name + ".textproto"), "w") as f:
        f.write(text_format.MessageToString(feed))
    return {"path": path, "bytes": len(data), "entities": len(feed.entity), "content_changed": changed,
            "file_rewritten": old != data, "timestamp": feed.header.timestamp, "sha256_semantic": h}


def new_feed(args):
    f = rt.FeedMessage()
    f.header.gtfs_realtime_version = "2.0"
    f.header.incrementality = rt.FeedHeader.FULL_DATASET
    if args.static_version:
        f.header.feed_version = args.static_version  # lets the app ignore trip updates built for another folder
    return f


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--schedules-html")
    ap.add_argument("--parsed-dir")
    ap.add_argument("--item", action="append", default=[], help="DATE,URL,PARSED.json")
    ap.add_argument("--gtfs", required=True)
    ap.add_argument("--static-version", required=True, help="RailMe prodCsvFolder the baseline came from")
    ap.add_argument("--feed-data-folder", help="prodCsvFolder currently in feedData.json; if it differs from "
                                               "--static-version, no trip updates are published")
    ap.add_argument("--official-gtfs")
    ap.add_argument("--timetable-parsed", help="parser output of the regular PATCO timetable PDF (reference for "
                                               "explaining outside-band differences; ignored in band scope)")
    ap.add_argument("--reference-parsed", action="append", default=[],
                    help="parsed earlier special PDFs (repeatable): extra candidates when naming the base a "
                         "mismatching PDF was built from")
    ap.add_argument("--scope", choices=["highlight", "whole", "band"], default="highlight",
                    help="highlight: verify outside bands, publish in-band changes only on a base mismatch; "
                         "whole: whole-PDF diff for every PDF (swap detector only); "
                         "band: partial PDF -> PDF inside band windows only, else the whole PDF, no checks "
                         "(--official-gtfs/--timetable-parsed/--reference-parsed are ignored); every --policy "
                         "sets band")
    ap.add_argument("--band-edge-cap", default="none",
                    help="band scope: cap (minutes) on how far a band window reaches towards the neighbouring "
                         "non-highlighted row, or 'none' (default: up to that row)")
    ap.add_argument("--band-classify", choices=["pdf", "table"], default="pdf",
                    help="band scope: 'pdf' (default) one class per PDF, an unhighlighted table of a partial PDF is "
                         "not used; 'table' uses such a table whole")
    ap.add_argument("--band-colour-agnostic", action="store_true",
                    help="band scope: class from the highlights the parser found, whatever their colour (ignore the "
                         "old parser's 'non-yellow highlight' warning)")
    ap.add_argument("--band-require-full-row", action="store_true",
                    help="band scope: partial only if at least one row is fully highlighted (cell-only marks -> whole PDF)")
    ap.add_argument("--band-base-match-min", type=float, default=None,
                    help="band scope: percent; a partial PDF whose non-highlighted rows equal RailMe static below this "
                         "is used whole (full-day special) and notifies")
    ap.add_argument("--parse-v3", action="store_true",
                    help="honour parser-v3 fields: agreement (disagree -> alert only + human check), human_check, "
                         "parse_flags (notify; rows printed with times going backwards are listed in "
                         "printed_as_given.json for the validator)")
    ap.add_argument("--policy", choices=["v3i", "v3i_guard", "owner"],
                    help="preset: v3i = --scope band --parse-v3 --band-colour-agnostic; v3i_guard = v3i + "
                         "--band-require-full-row --band-base-match-min 90; owner = the owner rule, "
                         "docs/POLICY_OWNER.md (band inputs: no reference data; --parse-v3; each highlighted block "
                         "replaces the RailMe trips between its neighbouring non-highlighted rows; --band-* options "
                         "are not used). The hourly job uses owner")
    ap.add_argument("--now", help="local America/New_York time, e.g. 2026-12-24T12:00 (default: now)")
    ap.add_argument("--horizon-days", type=int, default=7, help="alerts: service dates today-1 .. today+N")
    ap.add_argument("--tu-horizon-days", type=int, default=7,
                    help="TripUpdates: service dates today-1 .. today+N (default 7, like the default "
                         "--horizon-days, so every alerted date's trains are in the file)")
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--state")
    ap.add_argument("--tol", type=int, default=1)
    ap.add_argument("--retime-max", type=int, default=3)
    ap.add_argument("--publish-tol", type=int, default=0,
                    help="'unchanged' (within --tol) trips whose times still differ by more than this are corrected")
    ap.add_argument("--retimed-as", choices=["replace", "scheduled"], default="replace")
    ap.add_argument("--removed-as", choices=["deleted", "canceled"], default="deleted")
    ap.add_argument("--expire", choices=["date", "trip"], default="date",
                    help="drop TripUpdates when the whole service day is over (date) or trip by trip (trip)")
    ap.add_argument("--alerts-only", action="store_true")
    ap.add_argument("--reflected-text", action="store_true",
                    help="alerts of dates whose trip updates are in the output leave out 'that is not reflected "
                         "in RailMe' (they end '...operating on a special schedule.')")
    ap.add_argument("--lead-hours", type=float, default=None,
                    help="communication starts this long before midnight of the date, or before its service day "
                         "begins when that is earlier (11 PM the night before, on the Sunday the clocks go forward) "
                         "(default: unbounded, like feedData alerts)")
    ap.add_argument("--no-agency-entity-for-directional", action="store_true")
    ap.add_argument("--schedules-url", default="https://www.ridepatco.org/schedules/schedules.asp",
                    help="alert url when one date has several PDFs (a conflict or a split pair)")
    ap.add_argument("--agency-id", default="PATCO")
    ap.add_argument("--route-id", default="1")
    ap.add_argument("--headsign-wb", default="Philadelphia Local")
    ap.add_argument("--headsign-eb", default="Lindenwold Local")
    ap.add_argument("--discovery-result",
                    help="discovery's hand-off (discover_result.json, schema patco-discovery-handoff-1) instead of "
                         "--schedules-html/--item; needs --policy owner. Not authoritative -> exit 2 (keep previous)")
    ap.add_argument("--parsed-map", help="with --discovery-result: JSON {url: parse JSON path or null}")
    ap.add_argument("--plain-alerts", action="store_true",
                    help="also write patco_alerts_plain.pb, every alert in the 'not reflected in RailMe' wording "
                         "(the alerts-only fallback when the trip updates cannot be published)")
    ap.add_argument("--test-fail-trip-updates", action="append", default=[], help=argparse.SUPPRESS)
    ap.add_argument("--withhold-trip-updates", action="append", default=[], metavar="YYYY-MM-DD",
                    help="--policy owner: publish no trip updates for this service date (repeatable); its alert "
                         "says 'not reflected in RailMe'. The hourly job uses it when the validator rejects that "
                         "date's trip updates, so that the other dates keep theirs")
    args = ap.parse_args()
    if args.withhold_trip_updates and args.policy != "owner":
        ap.error("--withhold-trip-updates needs --policy owner")
    if args.discovery_result and (args.schedules_html or args.item):
        ap.error("--discovery-result replaces --schedules-html / --item")
    if args.discovery_result and args.policy != "owner":
        ap.error("--discovery-result needs --policy owner")
    args.owner_rule = args.policy == "owner"
    if args.policy:
        args.scope, args.parse_v3, args.band_colour_agnostic = "band", True, True
        if args.policy == "v3i_guard":
            args.band_require_full_row = True
            if args.band_base_match_min is None:
                args.band_base_match_min = 90.0

    os.makedirs(args.out_dir, exist_ok=True)
    now = dt.datetime.fromisoformat(args.now).replace(tzinfo=TZ) if args.now else dt.datetime.now(TZ)
    now_ts = int(now.timestamp())
    today = now.date()
    state_path = args.state or os.path.join(args.out_dir, "state.json")
    state = json.load(open(state_path)) if os.path.exists(state_path) else {}

    g = D.Gtfs(args.gtfs)
    band = args.scope == "band"     # band scope uses no reference data at all
    args._band_cap = None if str(args.band_edge_cap).lower() == "none" else int(args.band_edge_cap)
    official = D.Gtfs(args.official_gtfs, lenient=True) if args.official_gtfs and not band else None
    args._timetable = json.load(open(args.timetable_parsed)) if args.timetable_parsed and not band else None
    args._reference_parsed = [json.load(open(x)) for x in sorted(args.reference_parsed)] if not band else []

    items, page, disc = [], None, None
    args._date_ref = now
    if args.discovery_result:
        disc = json.load(open(args.discovery_result))
        if disc.get("handoff_schema") != HANDOFF_SCHEMA:
            print("discovery result has schema %r, expected %r: keeping previous output, not publishing" % (
                disc.get("handoff_schema"), HANDOFF_SCHEMA), file=sys.stderr)
            sys.exit(2)
        if not disc.get("authoritative"):
            print("discovery page status %r is not authoritative: keeping previous output, not publishing" %
                  disc.get("page_status"), file=sys.stderr)
            sys.exit(2)
        args._date_ref = dt.datetime.fromisoformat(disc["fetched_at"])
    if args.schedules_html:
        raw = open(args.schedules_html, "rb").read().decode("cp1252", errors="replace")
        page = parse_schedules_page(raw)
        if not page["heading_found"]:
            print("schedules page has no 'Special Schedule(s)' heading: keeping previous state, not publishing",
                  file=sys.stderr)
            sys.exit(2)
        items.extend(page["items"])
    for spec in args.item:
        d_, url, pj = spec.split(",", 2)
        items.append({"url": url, "link_text": None, "date": dt.date.fromisoformat(d_), "label": None, "_parsed": pj})

    by_date = {}
    for it in items:
        d_ = it.get("date") or filename_info(it["url"])["date"]
        by_date.setdefault(d_, []).append(it["url"])

    decisions, used_ids, conflict_alerted = [], set(), set()
    alerts, tus = new_feed(args), new_feed(args)
    alerts_plain = new_feed(args) if args.plain_alerts else None
    test_fail = {dt.date.fromisoformat(x) for x in args.test_fail_trip_updates}
    withhold = {dt.date.fromisoformat(x) for x in args.withhold_trip_updates}
    if disc is not None:
        # discovery decided the dates, the groups (split / multiple documents) and what is alert only
        pmap = json.load(open(args.parsed_map)) if args.parsed_map else {}

        def parsed_of(url):
            pj = pmap.get(url)
            return json.load(open(pj)) if pj and os.path.exists(pj) else None
        units = discovery_units(disc, parsed_of)
    else:
        loaded = []
        for it in items:
            pj = it.get("_parsed") or (os.path.join(args.parsed_dir, os.path.splitext(filename_info(it["url"])["base"])[0] + ".json")
                                       if args.parsed_dir else None)
            loaded.append((it, json.load(open(pj)) if pj and os.path.exists(pj) else None))
        # owner rule: an EB-only + WB-only pair listed for one date is one item (split_pair_item); other items stay
        # one unit each
        units = [("pdf", it, parsed) for it, parsed in (owner_units(loaded) if args.owner_rule else loaded)]
    for unit in units:
        if unit[0] == "alert":
            dec = unit[1]
        else:
            _, it, parsed = unit
            d_ = it.get("date") or filename_info(it["url"])["date"]
            same = [it["url"]] if (it.get("_parts") or disc is not None) else by_date.get(d_, [it["url"]])
            if args.owner_rule:
                # an exception on one PDF (e.g. a malformed parse) costs that PDF's trip updates only: it gets a
                # whole-day alert ('not reflected') and a notification; the other dates are unaffected
                try:
                    dec = evaluate_item(it, parsed, g, official, args, same)
                except Exception as ex:  # noqa: BLE001
                    err_ = "%s: %s" % (type(ex).__name__, ex)
                    dec = alert_only_decision(it, d_, ["builder error while evaluating this PDF (%s): whole-day alert "
                                                       "only" % err_[:300]],
                                              finding={"kind": "builder_unit_failed", "severity": "error",
                                                       "notify": True,
                                                       "summary": "evaluating this PDF raised %s: whole-day alert only, "
                                                                  "no trip updates" % err_[:300],
                                                       "action": "builder bug or bad parse: check this PDF"})
                    dec["unit_failed"] = err_[:300]
            else:
                dec = evaluate_item(it, parsed, g, official, args, same)
        if dec.get("_date_findings"):
            dec["findings"] = list(dec.get("findings") or []) + dec["_date_findings"]
        if dec.get("_parse_flags"):
            dec["findings"] = list(dec.get("findings") or []) + [printed_as_given_finding(dec["_parse_flags"])]
        sd = dec["service_date"]
        if dec.get("hold") and sd is None:   # owner date rule: undated / conflict without a link date
            dec["published"] = "nothing (held for human check: no service date decided)"
        elif sd is None or sd < today - dt.timedelta(days=1) or sd > today + dt.timedelta(days=args.horizon_days):
            dec["published"] = "outside horizon [%s, %s]" % (today - dt.timedelta(days=1),
                                                             today + dt.timedelta(days=args.horizon_days))
        elif dec["mode"] == "skip":
            dec["published"] = "nothing"
        elif dec.get("hold"):
            dec["published"] = "nothing (held for human check: service date uncertain)"
        elif dec.get("conflict") and sd in conflict_alerted:
            dec["published"] = "nothing (covered by the first alert for this date)"
        else:
            if dec.get("conflict"):
                conflict_alerted.add(sd)
            # trip updates first (into a scratch feed), so that the alert may leave out "that is not reflected in
            # RailMe" only if this date's trip updates really are in the same output
            tu_planned = dec["mode"] == "trip_updates" and sd <= today + dt.timedelta(days=args.tu_horizon_days)
            tmp, st, tu_err = None, None, None
            keys_before = set(dec)
            if tu_planned:
                tmp = new_feed(args)
                if args.owner_rule:   # owner: a failure here costs this date's trip updates, never its alert
                    try:
                        if sd in test_fail:
                            raise RuntimeError("injected test failure (--test-fail-trip-updates %s)" % sd)
                        if sd in withhold:
                            raise RuntimeError("withheld (--withhold-trip-updates %s): the validator rejected this "
                                               "date's trip updates" % sd)
                        st = build_trip_updates(tmp, dec, g, args, now_ts, used_ids)
                    except Exception as ex:  # noqa: BLE001
                        tu_err = "%s: %s" % (type(ex).__name__, ex)
                else:
                    st = build_trip_updates(tmp, dec, g, args, now_ts, used_ids)
            n_tu = len(tmp.entity) if (tmp is not None and tu_err is None) else 0
            ent, why = build_alert(alerts, dec, args, now_ts, reflected=bool(args.reflected_text and n_tu > 0))
            if alerts_plain is not None:
                build_alert(alerts_plain, dec, args, now_ts, reflected=False, record=False)
            dec["published"] = "alert" if ent is not None else "alert %s" % why
            if dec["mode"] == "trip_updates" and not tu_planned:
                dec["published"] += " (trip_updates held: beyond --tu-horizon-days)"
            elif tu_err is not None:
                dec["tu_failed"] = tu_err
                dec["published"] += " (trip_updates FAILED, not published: %s)" % tu_err
                dec["findings"] = list(dec.get("findings") or []) + [{
                    "kind": "trip_update_build_failed", "severity": "error", "notify": True,
                    "summary": "building the trip updates failed (%s): alert only, worded 'not reflected in RailMe'"
                               % tu_err, "action": "builder bug or bad parse: check this PDF"}]
            elif dec["mode"] == "trip_updates":
                for e_ in tmp.entity:
                    tus.entity.add().CopyFrom(e_)
                dec["published"] += " + trip_updates(%d deleted/%d canceled/%d new/%d scheduled; %d expired)" % (
                    st["deleted"], st["canceled"], st["new"], st["scheduled"], st["expired"])
            for k in [k for k in dec if k not in keys_before and k not in ("alert", "published", "tu_failed",
                                                                           "findings")]:
                if tu_err is not None:
                    dec.pop(k)   # nothing of this date's trip updates is published
                else:   # keys the trip-update build added go last, after 'alert' and 'published' (stable key order)
                    dec[k] = dec.pop(k)
            if args.owner_rule:
                dec["trip_updates_included"] = n_tu
                dec["alert_wording"] = ("reflected" if (ent is not None and args.reflected_text and n_tu > 0)
                                        else "not_reflected" if ent is not None else None)
        decisions.append(dec)

    findings = collect_findings(decisions)
    res_a = finalize(alerts, "patco_alerts", state, now_ts, args.out_dir)
    res_t = finalize(tus, "patco_trip_updates", state, now_ts, args.out_dir)
    res_p = finalize(alerts_plain, "patco_alerts_plain", state, now_ts, args.out_dir) if alerts_plain is not None \
        else None
    with open(state_path, "w") as f:
        json.dump(state, f, indent=1)

    def jsonable(dec):
        o = {k: v for k, v in dec.items() if not k.startswith("_")}
        o["service_date"] = dec["service_date"].isoformat() if dec["service_date"] else None
        o["file"] = dict(dec["file"], date=dec["file"]["date"].isoformat() if dec["file"]["date"] else None)
        o["windows"] = {d: [(D.fmt_min(a), D.fmt_min(b)) for a, b in ws] for d, ws in dec["windows"].items()}
        return o
    out = {"now": now.isoformat(), "page": {"heading_found": page["heading_found"], "empty": page["empty"],
                                            "items": len(page["items"])} if page else None,
           "settings": dict({k: getattr(args, k) for k in ("static_version", "tol", "retime_max", "publish_tol", "retimed_as", "removed_as",
                                                           "horizon_days", "tu_horizon_days", "lead_hours", "reflected_text", "expire",
                                                           "scope")},
                            **({"band_edge_cap": args._band_cap, "band_classify": args.band_classify} if band else {}),
                            **({k: getattr(args, k) for k in ("policy", "parse_v3", "band_colour_agnostic",
                                                              "band_require_full_row", "band_base_match_min")}
                               if (args.policy or args.parse_v3 or args.band_colour_agnostic
                                   or args.band_require_full_row or args.band_base_match_min is not None) else {})),
           "outputs": dict({"alerts": res_a, "trip_updates": res_t}, **({"alerts_plain": res_p} if res_p else {})),
           "decisions": [jsonable(d) for d in decisions]}
    if disc is not None:
        out["discovery"] = {k: disc.get(k) for k in ("version", "handoff_schema", "date_rule", "fetched_at",
                                                     "page_url", "page_status", "authoritative")}
        out["discovery"]["publish_files"] = len(disc.get("publish") or [])
        out["discovery"]["publish_dates"] = [d["service_date"] for d in disc.get("publish_by_date") or []]
    if args.owner_rule and (disc is not None or args.plain_alerts):
        out["trip_update_failures"] = [{"service_date": d["service_date"].isoformat(), "file": d["file"]["base"],
                                        "error": d["tu_failed"]} for d in decisions if d.get("tu_failed")]
    with open(os.path.join(args.out_dir, "decisions.json"), "w") as f:
        json.dump(out, f, indent=1, default=str)
    with open(os.path.join(args.out_dir, "findings.json"), "w") as f:
        json.dump({"now": out["now"], "scope": args.scope, "notifications": notifications(findings),
                   "findings": findings}, f, indent=1, default=str, sort_keys=True)
    with open(os.path.join(args.out_dir, "summary.md"), "w") as f:
        f.write(run_summary(out, findings))
    if args.parse_v3:
        pag = sorted(t for d in decisions for t in d.get("printed_as_given_trip_ids") or [])
        with open(os.path.join(args.out_dir, "printed_as_given.json"), "w") as f:
            json.dump({"trip_ids": pag, "why": "NEW trips built from PDF rows whose printed times go backwards "
                                               "(parse_flags nonmonotonic_trip); published as printed"}, f, indent=1)
    print(json.dumps({"now": out["now"], "outputs": out["outputs"],
                      **({"trip_update_failures": out["trip_update_failures"]} if "trip_update_failures" in out else {}),
                      "decisions": [{"date": d["service_date"], "file": d["file"]["base"], "mode": d["mode"],
                                     "published": d.get("published"), "human_check": d["human_check"],
                                     "window_source": d["window_source"], "windows": d["windows"],
                                     "reasons": d["reasons"]} for d in out["decisions"]]}, indent=1, default=str))


if __name__ == "__main__":
    main()
