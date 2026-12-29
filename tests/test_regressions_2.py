#!/usr/bin/env python3
"""More regression checks across the owner rule, discovery, the fetch layer and patco_hourly.

run:  python -I tests/test_regressions_2.py        (writes under tests/_out/regressions_2/)

Deterministic, no network (DNS is a stub inside this process; no socket reaches a server), every input built in code,
except the saved live page fixtures/web/schedules.asp.html (read as text) and, for the patco_hourly crash hook, the
fetch cache of the live run of 2026-12-26 (rebuilt from fixtures/ into tests/_out/regressions_2/fetch_cache) and the
RailMe GTFS folder fixtures/patco_20251201_faresV2 (read as data; nothing executed).
What this proves, by check number:
  owner rule (synthetic parse + GTFS)
  1   a key corrected past the next train makes the order uncertain (alert only); a smaller correction is published
      and notified
  2   a neighbour row whose key equals the last block row's key: alert only (an exact RailMe twin is fine)
  3   one train printed at both sides of a table join with different times: replaced once and notified, or alert
      only when the two copies differ
  4   a highlighted row after midnight while RailMe keeps the night's owl trains in the next date: alert only
  5   typos that are published are notified in every class (no-highlight PDF, highlighted row)
  discovery
  6   an href with an unbalanced bracket in the host does not crash discovery; the URL helpers are total on it
  7   an authority with a space or backtick is no link
  8   dated items without links next to an undated note: not authoritative, nothing published, items kept in state
  9   a truncated page: not authoritative and nothing published
  10  non-authoritative runs raise one page issue key (page:not_authoritative), from the 3rd run on
  11  odd markup (a <![foo[ ]]> declaration, meta charsets idna / undefined) parses like the plain page
  12  dates: the first date stated wins; MARATHON 5K is not March 5; month names
  fetch layer
  13  DNS rebinding is refused at connect time; the default opener uses the vetted handlers and no proxy
  patco_hourly
  14  a cached parse that is not a JSON object is refused; a crash in a step exits 2 with a keyed issue and
      publishes nothing
"""
import copy
import datetime as dt
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import types
import urllib.request
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common  # noqa: E402  (puts patco/ on sys.path)
import patco_special_diff as D  # noqa: E402
import patco_build_feed as B  # noqa: E402
import patco_discover as P  # noqa: E402
import patco_discover_fetch as F  # noqa: E402
import patco_dates as PD  # noqa: E402
import patco_hourly as HR  # noqa: E402

PY = [sys.executable, "-I"]
TZ = ZoneInfo("America/New_York")
OUT = common.out_dir("regressions_2")
FAIL = []
RUN = [0, 2, 3, 6, 8, 10, 12, 16, 18, 22, 24, 26, 27, 28]
H = lambda h, m: h * 60 + m  # noqa: E731
DATE = dt.date(2026, 12, 2)
T12 = "WEDNESDAY, 12/2"


def check(name, cond, info=""):
    print("%-4s %s %s" % ("ok" if cond else "FAIL", name, "" if cond else info))
    if not cond:
        FAIL.append(name)


# ------------------------------------------------------------------ synthetic parse + GTFS (as in test_regressions_1.py)
def fm(m):
    return "%02d:%02d" % (m // 60, m % 60)


def times_of(direction, t0, skip=()):
    return {st: t0 + RUN[i] for i, st in enumerate(D.ORDER[direction]) if st not in skip}


def row(direction, t0, hl=False, shift=None):
    """shift: {served-station index: minutes} added to those cells."""
    t = times_of(direction, t0)
    names = [s for s in D.ORDER[direction] if s in t]
    for k, d in (shift or {}).items():
        t[names[k]] += d
    return {"times": t, "hl": hl}


def slowed(direction, t0, frm, d, hl=True):
    return row(direction, t0, hl, {k: d for k in range(frm, len(RUN))})


def mk_parse(tables, date=DATE, src="synthetic.pdf"):
    dirs = []
    for direction, title, rows in tables:
        trips = [{"row": r.get("row", i), "times": {st: (fm(r["times"][st]) if st in r["times"] else None)
                                                    for st in D.ORDER[direction]},
                  "highlighted": bool(r.get("hl")), "partial_highlight": False, "skipped": [], "missing": []}
                 for i, r in enumerate(rows, 1)]
        dirs.append({"direction": direction, "table": title, "trips": trips})
    return {"source_file": src, "title": src, "service_date": date.isoformat(), "confidence": "high",
            "agreement": {"agree": True, "disagreement_count": 0}, "human_check": False, "parse_flags": [],
            "warnings": [], "legends": [], "directions": dirs}


def mk_gtfs(name, trips):
    path = os.path.join(OUT, name)
    os.makedirs(path)
    sid = {st: "S%d" % (i + 1) for i, st in enumerate(D.STATIONS_WB)}

    def w(fn, header, rows):
        with open(os.path.join(path, fn), "w") as f:
            f.write(",".join(header) + "\n")
            for r in rows:
                f.write(",".join(str(x) for x in r) + "\n")
    w("agency.txt", ["agency_id", "agency_name", "agency_url", "agency_timezone"],
      [["PATCO", "PATCO", "https://www.ridepatco.org", "America/New_York"]])
    w("stops.txt", ["stop_id", "stop_name", "stop_lat", "stop_lon"],
      [[sid[st], '"%s"' % st, "39.9", "-75.1"] for st in D.STATIONS_WB])
    w("routes.txt", ["route_id", "agency_id", "route_short_name", "route_long_name", "route_type"],
      [["1", "PATCO", "PATCO", "PATCO Speedline", "1"]])
    w("calendar.txt", ["service_id", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
                       "start_date", "end_date"], [["ALL", 1, 1, 1, 1, 1, 1, 1, "20260101", "20271231"]])
    w("calendar_dates.txt", ["service_id", "date", "exception_type"], [])
    w("trips.txt", ["route_id", "service_id", "trip_id", "trip_headsign", "direction_id", "shape_id"],
      [["1", "ALL", tid, "x", 0 if d == "westbound" else 1, "SH_%s" % d[0]] for tid, d, _ in trips])
    st_rows = []
    for tid, d, tm in trips:
        for seq, st in enumerate([s for s in D.ORDER[d] if s in tm], 1):
            hh = "%02d:%02d:00" % (tm[st] // 60, tm[st] % 60)
            st_rows.append([tid, hh, hh, sid[st], seq])
    w("stop_times.txt", ["trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence"], st_rows)
    return path


def railme(t0s, direction="westbound"):
    return [("%s%04d" % (direction[0].upper(), t), direction, times_of(direction, t)) for t in t0s]


def bargs(**kw):
    a = types.SimpleNamespace(parse_v3=True, tol=1, retime_max=3, scope="band", owner_rule=True, policy="owner",
                              publish_tol=0, alerts_only=False, feed_data_folder=None, static_version="synthetic",
                              lead_hours=None, agency_id="PATCO", route_id="1", no_agency_entity_for_directional=False,
                              reflected_text=False, schedules_url="https://www.ridepatco.org/schedules/schedules.asp")
    a.__dict__.update(kw)
    return a


def evaluate(parsed, gdir, date=DATE):
    g = D.Gtfs(gdir)
    it = {"url": "https://www.ridepatco.org/schedules/%s.pdf" % date.isoformat(), "link_text": None, "date": date,
          "label": None}
    return B.evaluate_item(it, parsed, g, None, bargs(), [it["url"]]), g


def notify_kinds(dec):
    return sorted(set(f["kind"] for f in dec.get("findings") or [] if f.get("notify")))


def deleted(recs):
    return sorted(r["static"]["trip_id"] for r in recs if r.get("owner_act") in ("del", "del_add"))


def added(recs):
    return sorted(r["pdf"]["first"] for r in recs if r.get("owner_act") in ("add", "del_add"))


BASE = [H(7, 0) + 12 * i for i in range(31)]                      # 07:00 .. 13:00 every 12 min, both directions
G = mk_gtfs("gtfs_base", railme(BASE) + railme(BASE, "eastbound"))
EB = ("eastbound", T12, [row("eastbound", t) for t in BASE])


def wb(replace):
    """BASE WB rows with rows replaced: {t0: row or [rows]}."""
    out = []
    for t in BASE:
        r = replace.get(t, row("westbound", t))
        out += r if isinstance(r, list) else [r]
    return out


# ---- 1: a single highlighted row slowed from its 2nd station by more than the gap to the next train (12 min)
dec, _ = evaluate(mk_parse([("westbound", T12, wb({H(9, 36): slowed("westbound", H(9, 36), 1, 14)})), EB]), G)
check("1a highlighted row slowed +14 from the 2nd station (gap 12): alert only + notify owner_key_correction_reorders",
      dec["mode"] == "alert_only" and "owner_key_correction_reorders" in notify_kinds(dec)
      and dec["scope"].get("order_uncertain"), (dec["mode"], notify_kinds(dec)))
dec, _ = evaluate(mk_parse([("westbound", T12, wb({H(9, 36): slowed("westbound", H(9, 36), 1, 8)})), EB]), G)
check("1b the same row slowed +8 (< gap): trip updates, RailMe 09:36 replaced, notify owner_published_row_key_corrected",
      dec["mode"] == "trip_updates" and deleted(dec["_recs"]) == ["W%04d" % H(9, 36)]
      and "owner_key_correction_reorders" not in notify_kinds(dec)
      and "owner_published_row_key_corrected" in notify_kinds(dec), (dec["mode"], deleted(dec["_recs"]), notify_kinds(dec)))
nb = slowed("westbound", H(9, 48), 1, 14, hl=False)
dec, _ = evaluate(mk_parse([("westbound", T12, wb({H(9, 36): slowed("westbound", H(9, 36), 4, 3), H(9, 48): nb})),
                            EB]), G)
check("1c a non-highlighted neighbour slowed +14 from the 2nd station: alert only + notify owner_key_correction_reorders",
      dec["mode"] == "alert_only" and "owner_key_correction_reorders" in notify_kinds(dec), (dec["mode"], notify_kinds(dec)))
# typo of a RailMe train printed in its typo's place: first cell +14, the rest = RailMe 09:36
typo = row("westbound", H(9, 36), hl=True, shift={0: 14})
rows = [r for r in wb({}) if min(r["times"].values()) != H(9, 36)]
k = [i for i, r in enumerate(rows) if min(r["times"].values()) == H(9, 48)][0]
rows = rows[:k + 1] + [typo] + rows[k + 1:]
dec, _ = evaluate(mk_parse([("westbound", T12, rows), EB]), G)
check("1d first-cell typo printed after the next row, other cells = a RailMe train: not uncertain, published",
      dec["mode"] == "trip_updates" and not dec["scope"].get("order_uncertain")
      and "owner_key_correction_reorders" not in notify_kinds(dec), (dec["mode"], notify_kinds(dec), dec["reasons"][:3]))

# ---- 2: a neighbour whose 1st and 2nd cells are 26 min early: its key equals the last block row's key
blk = {H(9, 36): row("westbound", H(9, 30), True), H(9, 48): row("westbound", H(9, 50), True),
       H(10, 0): row("westbound", H(10, 10), True), H(10, 12): [], H(10, 24): []}
tie = row("westbound", H(10, 36), shift={0: -26, 1: -26})
dec, _ = evaluate(mk_parse([("westbound", T12, wb({**blk, H(10, 36): tie})), EB]), G)
check("2a neighbour key == block row key: alert only + notify owner_block_neighbour_same_key",
      dec["mode"] == "alert_only" and "owner_block_neighbour_same_key" in notify_kinds(dec), (dec["mode"], notify_kinds(dec)))
dec, _ = evaluate(mk_parse([("westbound", T12, wb(blk)), EB]), G)
check("2b control (no tie): trip updates, RailMe 09:36..10:24 deleted, no notification",
      dec["mode"] == "trip_updates" and len(deleted(dec["_recs"])) == 5 and not notify_kinds(dec),
      (dec["mode"], deleted(dec["_recs"]), notify_kinds(dec)))

same = row("westbound", H(10, 36), True, {len(RUN) - 1: 2})   # a highlighted extra train in the minute of RailMe 10:36
rows = wb({})
k = [i for i, r in enumerate(rows) if min(r["times"].values()) == H(10, 36)][0]
dec, _ = evaluate(mk_parse([("westbound", T12, rows[:k + 1] + [same] + rows[k + 1:]), EB]), G)
check("2c same key but the neighbour is an exact RailMe twin: trip updates, RailMe 10:36 kept, "
      "the highlighted row added", dec["mode"] == "trip_updates" and deleted(dec["_recs"]) == []
      and added(dec["_recs"]) == [H(10, 36)] and "owner_block_neighbour_same_key" not in notify_kinds(dec),
      (dec["mode"], deleted(dec["_recs"]), added(dec["_recs"]), notify_kinds(dec)))

# ---- 3: one train at both sides of a table join with different times
rows = wb({})
cut = [i for i, r in enumerate(rows) if min(r["times"].values()) == H(10, 0)][0]
hlcopy = slowed("westbound", H(10, 0), 4, 3)
tA, tB = rows[:cut + 1], [hlcopy] + rows[cut + 1:]
dec, _ = evaluate(mk_parse([("westbound", T12, tA), ("westbound", T12, tB), EB]), G)
check("3a plain 10:00 ends table A, highlighted slowed 10:00 starts table B: RailMe 10:00 replaced + notify",
      dec["mode"] == "trip_updates" and deleted(dec["_recs"]) == ["W%04d" % H(10, 0)]
      and added(dec["_recs"]) == [H(10, 0)] and "owner_table_join_near_repeat" in notify_kinds(dec),
      (dec["mode"], deleted(dec["_recs"]), added(dec["_recs"]), notify_kinds(dec)))
dec, _ = evaluate(mk_parse([("westbound", T12, rows[:cut] + [hlcopy]), ("westbound", T12, [row("westbound", H(10, 0))]
                                                                          + rows[cut + 1:]), EB]), G)
check("3b highlighted copy ends table A, plain copy starts table B: same result",
      dec["mode"] == "trip_updates" and deleted(dec["_recs"]) == ["W%04d" % H(10, 0)]
      and "owner_table_join_near_repeat" in notify_kinds(dec), (dec["mode"], deleted(dec["_recs"]), notify_kinds(dec)))
dec, _ = evaluate(mk_parse([("westbound", T12, rows[:cut] + [hlcopy]),
                            ("westbound", T12, [slowed("westbound", H(10, 0), 4, 4)] + rows[cut + 1:]), EB]), G)
check("3c two different highlighted copies at the join: alert only + notify owner_table_join_near_repeat",
      dec["mode"] == "alert_only" and "owner_table_join_near_repeat" in notify_kinds(dec), (dec["mode"], notify_kinds(dec)))

# ---- 4: a highlighted row after midnight; RailMe keeps the night's owls in the next date's service
OWLS = [H(0, 0), H(1, 0), H(2, 0)]
G_OWL = mk_gtfs("gtfs_owls", railme(BASE + OWLS) + railme(BASE, "eastbound"))
G_LATE = mk_gtfs("gtfs_late_owl", railme(BASE + [H(3, 0)]) + railme(BASE, "eastbound"))
FRI = dt.date(2026, 12, 4)
owlrow = row("westbound", H(25, 10), True)
pw = mk_parse([("westbound", "FRIDAY, 12/4", wb({}) + [owlrow]), ("eastbound", "FRIDAY, 12/4", EB[2])], date=FRI)
dec, _ = evaluate(pw, G_OWL, FRI)
check("4a Friday highlighted 25:10 with RailMe owls 00:00/01:00 next day: alert only + notify owner_rows_after_midnight",
      dec["mode"] == "alert_only" and "owner_rows_after_midnight" in notify_kinds(dec), (dec["mode"], notify_kinds(dec)))
dec, _ = evaluate(pw, G_LATE, FRI)
check("4b control: next day's first RailMe owl at 03:00 (after the row's 01:38 arrival): trip updates",
      dec["mode"] == "trip_updates" and "owner_rows_after_midnight" not in notify_kinds(dec)
      and H(25, 10) in added(dec["_recs"]), (dec["mode"], notify_kinds(dec)))

# ---- 5: published typos are notified in every class
nohl = [r if min(r["times"].values()) != H(9, 36) else row("westbound", H(9, 36), shift={0: -5}) for r in wb({})]
eb_nohl = [row("eastbound", t) for t in BASE]
dec, _ = evaluate(mk_parse([("westbound", T12, nohl), ("eastbound", T12, eb_nohl)]), G)
check("5a no-highlight PDF with a -5 first-cell typo: published (whole PDF) + notify owner_published_row_key_corrected",
      dec["mode"] == "trip_updates" and dec["scope"]["class"] == "no_highlight"
      and "owner_published_row_key_corrected" in notify_kinds(dec), (dec["mode"], dec["scope"]["class"], notify_kinds(dec)))
sus = row("westbound", H(9, 36), True, {0: -5, **{k: 4 for k in range(3, len(RUN))}})
dec, _ = evaluate(mk_parse([("westbound", T12, wb({H(9, 36): sus})), EB]), G)
check("5b highlighted row: -5 typo + slow zone from the 4th station (no correction): notify first_cell_suspect, "
      "published as printed", dec["mode"] == "trip_updates" and "owner_published_row_first_cell_suspect" in notify_kinds(dec)
      and added(dec["_recs"]) == [H(9, 31)], (dec["mode"], notify_kinds(dec), added(dec["_recs"])))

# ------------------------------------------------------------------ discovery
LIVE = open(common.LIVE_PAGE, encoding="latin-1").read()
UL = re.search(r"<UL>.*?</UL>", LIVE, re.S)
NOW = dt.datetime(2026, 12, 26, 18, 0, tzinfo=TZ)
PAGE_URL = "https://www.ridepatco.org/schedules/schedules.asp"


def page(items):
    return LIVE[:UL.start()] + "<UL>\n" + "\n".join(items) + "\n</UL>" + LIVE[UL.end():]


def disc(html, prev=None, now=NOW, **cfg):
    base = {"known_hosts": ["www.ridepatco.org", "www.drpa.org"]}
    base.update(cfg)
    return P.discover(html, PAGE_URL, now, {}, prev, base)


def codes(res, code):
    return [n["key"] for n in res["notifications"] if n["code"] == code and n["severity"] == "issue"]


def issue_keys(res):
    return sorted(n["key"] for n in res["notifications"] if n["severity"] == "issue")


I28 = '<LI><A HREF="https://www.ridepatco.org/schedules/TW_2026-12-28.pdf">Monday, December 28, 2026</A>'
I29 = '<LI><A HREF="https://www.ridepatco.org/schedules/TW_2026-12-29.pdf">Tuesday, December 29, 2026</A>'
BAD29 = '<LI><A HREF="https://[www.ridepatco.org/schedules/TW_2026-12-29.pdf">Tuesday, December 29, 2026</A>'
try:
    r = disc(page([I28, BAD29]))
    ok = True
except ValueError as e:
    ok, r = False, {"error": repr(e)}
check("6a href with an unbalanced bracket in the host: no exception; the item is a dated item without link",
      ok and r["page_status"] == "ok" and len(codes(r, "dated_item_without_link")) == 1
      and [x["service_date"] for x in r["items"]] == ["2026-12-28"], r if not ok else (r["page_status"], issue_keys(r)))
check("6b resolve_href / url_kind_hint / norm_url / url_key are total on that href",
      P.resolve_href(PAGE_URL, "https://[www.x/a.pdf") is None and P.url_kind_hint("https://[www.x/a.pdf") == "bad"
      and P.norm_url("https://[www.x/a.pdf").startswith("invalid:") and isinstance(P.url_key("https://[www.x/a.pdf"), str))
check("7 an authority with a space or backtick is no link; IPv6 literal and normal URLs unchanged",
      P.resolve_href(PAGE_URL, "https://user:p w@www.ridepatco.org/a.pdf") is None
      and P.resolve_href(PAGE_URL, "//a`b/x.pdf") is None
      and P.resolve_href(PAGE_URL, "http://[::1]/a.pdf") == "http://[::1]/a.pdf"
      and P.resolve_href(PAGE_URL, "TW 2026-12-26.pdf") == "https://www.ridepatco.org/schedules/TW%202026-12-26.pdf")
good = disc(page([I28, I29]))
NOTE = "<LI>Trains will operate on a modified schedule. Check back later."
for name, li in [("plain text", "<LI>Tuesday, December 29, 2026 - special schedule"),
                 ("href #", '<LI><A HREF="#">Tuesday, December 29, 2026</A>'),
                 ("javascript:", '<LI><A HREF="javascript:void(0)">Tuesday, December 29, 2026</A>')]:
    r = disc(page([li.replace("29", "28").replace("Tuesday", "Monday"), li, NOTE]), good["state"],
             now=NOW + dt.timedelta(hours=1))
    check("8a %s dated items + an undated note: dated_items_without_links, not authoritative, publish empty, both "
          "items kept in state" % name,
          r["page_status"] == "dated_items_without_links" and r["authoritative"] is False and r["publish"] == []
          and sorted(p.get("service_date") for p in r["state"]["items"].values()) == ["2026-12-28", "2026-12-29"],
          (r["page_status"], r["authoritative"], len(r["publish"]),
           sorted(p.get("service_date") for p in (r["state"].get("items") or {}).values())))
r = disc(page([I28, "<LI>Tuesday, December 29, 2026 - special schedule"]))
check("8b one good link + one dated item without link on a first run: page ok (the good item publishes)",
      r["page_status"] == "ok" and r["authoritative"] and len(codes(r, "dated_item_without_link")) == 1,
      (r["page_status"], issue_keys(r)))
cutp = page([I28])
cutp = cutp[:int(len(cutp) * 0.9)]
t_on = disc(cutp, good["state"], now=NOW + dt.timedelta(hours=1), require_html_end=True)
check("9 truncated page: not authoritative and publish == []",
      t_on["page_status"] == "truncated" and t_on["publish"] == [] and not t_on.get("publish_by_date"),
      (t_on["page_status"], t_on["publish"], t_on.get("publish_by_date")))
st = good["state"]
keys, stats = [], []
for i, html in enumerate([cutp, page([]).replace("Special Schedule", "Other Things"), "<html><body>x</body></html>",
                          cutp, page([]).replace("Special Schedule", "Other Things")]):
    rr = disc(html, st, now=NOW + dt.timedelta(hours=i + 1), require_html_end=True)
    st = rr["state"]
    stats.append(rr["page_status"])
    keys.append([k for k in issue_keys(rr) if k.startswith("page:")])
check("10 five non-authoritative runs with 2 different statuses: the only page issue key is page:not_authoritative "
      "(raised from the 3rd run on, as before)", len(set(stats)) == 2 and keys[:2] == [[], []]
      and all(k == ["page:not_authoritative"] for k in keys[2:]), (stats, keys))
for name, html in [("<![foo[ x ]]> declaration", page([I28, I29]).replace("<UL>", "<![foo[ x ]]><UL>", 1)),
                   ("meta charset idna", page([I28, I29]).replace("<head>", "<head><meta charset='idna'>", 1)),
                   ("meta charset undefined", page([I28, I29]).replace("<head>", "<head><meta charset='undefined'>", 1))]:
    try:
        rr = disc(html.encode("cp1252", errors="replace"))
        res = (rr["page_status"], len(rr["items"]))
    except Exception as e:  # noqa: BLE001
        res = repr(e)
    check("11 markup %s: parsed like the plain page" % name, res == (good["page_status"], len(good["items"])), res)

# ---- 12: dates
ref = dt.date(2026, 12, 26)
check("12a first date stated wins across the numeric and long forms",
      PD.parse_text_date("Sunday, 12/27 | modified service until Dec 28", ref)[0] == dt.date(2026, 12, 27))
check("12b 'MARATHON 5K' is not March 5; 'SEPARATE 2-CAR' is not September 2",
      PD.parse_text_date("SATURDAY, 12/26 MARATHON 5K", ref)[0] == dt.date(2026, 12, 26)
      and PD.parse_text_date("MARATHON 5K", ref)[0] is None and PD.parse_text_date("SEPARATE 2-CAR TRAINS", ref)[0] is None)
check("12c full and abbreviated month names still parse (Dec. 28, December 28, Sept 2)",
      PD.parse_text_date("Dec. 28", ref)[0] == dt.date(2026, 12, 28)
      and PD.parse_text_date("Monday, December 28, 2026", ref)[0] == dt.date(2026, 12, 28)
      and PD.parse_text_date("Sept 2, 2027", ref)[0] == dt.date(2027, 9, 2))

# ------------------------------------------------------------------ fetch: DNS rebinding (stub resolver, no server)
_gai = socket.getaddrinfo
answers = []


def fake_gai(host, port, *a, **k):
    ip = answers.pop(0) if answers else "127.0.0.1"
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]


socket.getaddrinfo = fake_gai
try:
    answers[:] = ["93.184.216.34", "127.0.0.1"]
    F._check_host("https://rebind.example/a.pdf")   # first answer: public, passes
    try:
        F._vetted_connection(("rebind.example", 443), timeout=1)
        r4 = "connected"
    except F.FetchError as e:
        r4 = "refused: %s" % e
    answers[:] = ["10.0.0.5"]
    try:
        F._vetted_connection(("x.example", 80), timeout=1)
        r5 = "connected"
    except F.FetchError as e:
        r5 = "refused: %s" % e
finally:
    socket.getaddrinfo = _gai
check("13a the connection resolves again and gets 127.0.0.1: refused before any connect",
      r4.startswith("refused") and "127.0.0.1" in r4, r4)
check("13b a private answer (10.0.0.5) at connect time is refused", r5.startswith("refused") and "10.0.0.5" in r5, r5)
op = F.default_opener()
check("13c the default opener uses the vetted handlers and no proxy",
      any(isinstance(h, F._VettedHTTPSHandler) for h in op.handlers)
      and any(isinstance(h, F._VettedHTTPHandler) for h in op.handlers)
      and not any(type(h).__name__ == "ProxyHandler" and h.proxies for h in op.handlers))
# The https handler must work on this Python (3.12 removed check_hostname, so every live https fetch failed while
# the tests, which use plain http, passed). do_open is stubbed, so nothing connects
hs = next(h for h in op.handlers if isinstance(h, F._VettedHTTPSHandler))
hs.do_open = lambda conn_class, req, **kw: (conn_class, kw)
try:
    conn_class, kw = hs.https_open(urllib.request.Request("https://www.example.invalid/"))
    r6 = "ok" if conn_class is F._VettedHTTPSConnection else "wrong connection class %s" % conn_class
except Exception as e:
    r6 = "%s: %s" % (type(e).__name__, e)
check("13d the https handler opens a vetted connection on this Python", r6 == "ok", r6)
check("13e the vetted https connection checks the certificate and host name",
      F._VettedHTTPSConnection("www.example.invalid")._context.check_hostname
      and F._VettedHTTPSConnection("www.example.invalid")._context.verify_mode == ssl.CERT_REQUIRED)

# ------------------------------------------------------------------ hourly: crash hook and cache refusal
pj = os.path.join(OUT, "poisoned_parse.json")
with open(pj, "w") as f:
    f.write("[]")
try:
    HR._parse_brief(pj)
    pb = "accepted"
except ValueError as e:
    pb = "refused: %s" % e
check("14a _parse_brief refuses a cached parse that is not a JSON object", pb.startswith("refused"), pb)
check("14b stage_of_key maps patco-hourly:<step>_crashed to its step",
      [HR.stage_of_key("patco-hourly:%s_crashed" % s) for s in ("discovery", "parse", "build", "publish")]
      == ["discovery", "parse", "build", "publish"])
GT = common.GTFS
CACHE = common.make_live_fetch_cache(os.path.join(OUT, "fetch_cache"))
for step in ("discovery", "build"):
    d = os.path.join(OUT, "hourly_crash_%s" % step)
    cmd = PY + [common.HOURLY, "--offline", "--state-dir", d + "/state", "--out-dir", d + "/out",
                "--gtfs", GT, "--prod-csv-folder", "patco_20251201_faresV2",
                "--page", common.LIVE_PAGE,
                "--files-cache", CACHE, "--now", "2026-12-26T01:17:00",
                "--test-crash-in", step]
    p = subprocess.run(cmd, capture_output=True, text=True, cwd="/")
    try:
        nf = json.load(open(os.path.join(d, "out/notifications.json")))
        summ = json.load(open(os.path.join(d, "out/run_summary.json")))
        keys = [n["key"] for n in nf.get("issues") or []]
        res = (p.returncode, "patco-hourly:%s_crashed" % step in keys, (summ.get("crash") or {}).get("step"),
               summ.get("exit_code"), os.path.exists(os.path.join(d, "out/site/patco/realtime.pb")))
    except (OSError, ValueError) as e:
        res = (p.returncode, repr(e), p.stdout[-300:], p.stderr[-600:])
    check("14c hourly crash in the %s step: exit 2, issue patco-hourly:%s_crashed, run_summary.crash, nothing published"
          % (step, step), res == (2, True, step, 2, False), res)

print("ALL OK" if not FAIL else "FAILED: %s" % FAIL)
sys.exit(1 if FAIL else 0)
