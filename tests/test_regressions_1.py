#!/usr/bin/env python3
"""Regression checks across the owner rule, discovery, the fetch layer, patco_hourly and patco_combine_feeds.

run:  python -I tests/test_regressions_1.py        (writes under tests/_out/regressions_1/)

Deterministic, no network (safe_get gets a fake opener and a stubbed host check), every input built in code, except
fixtures/web/TW_2026-12-26.pdf (read as data and cut short into tests/_out/regressions_1/pdf/) and the saved live page
fixtures/web/schedules.asp.html (read as text). Nothing is executed from those files.
What this proves, by check number:
  owner rule (synthetic parse + GTFS)
  1   the skip gate compares exactly: a PDF equal to RailMe is skipped, rows 1 minute off are published
  2   two printed tables of one direction with the same title and row numbers restarting at 1: unique row ids, and
      the same schedule as one table
  3   a join row repeated at the top of the second table is counted once (and notified)
  4   an out-of-order neighbour row makes the order uncertain (alert only); a key is corrected only from a one-cell
      typo in the first cell
  5   highlighted rows in a table printed after midnight (00:xx): alert only
  6   dates in table titles (12/2/26, month names); two tables of one direction with different dates: alert only
  discovery
  7   a timetable newer than the RailMe folder is an issue on every run; a host outside the known list stays an
      issue (sticky_new_hosts)
  8   a page without its end (no </html>) is truncated, not authoritative
  9   a dated item without a usable link raises dated_item_without_link (past dates do not)
  fetch layer
  10  a body shorter than Content-Length is refused
  11  a PDF without %%EOF has a meta_error and is not usable
  patco_hourly
  12  issue key markers round-trip (safe_key, the workflow's jq capture) and stage_of_key
  13  a run that stops early resolves only the keys of the steps it ran; the rest are carried open
  14  rejected_dates maps validator error lines to dates (or None: withhold everything)
  15  the site folder holds only patco/realtime.pb
  patco_combine_feeds
  16  header.timestamp never moves backwards (the live file, the state, a first publish) and moves on every publish
  17  combined_checks: header.feed_version must name the RailMe folder
"""
import copy
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import types
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common  # noqa: E402  (puts patco/ on sys.path)
import patco_special_diff as D  # noqa: E402
import patco_build_feed as B  # noqa: E402
import patco_discover as P  # noqa: E402
import patco_discover_fetch as F  # noqa: E402
import patco_hourly as HR  # noqa: E402
from google.transit import gtfs_realtime_pb2 as rt  # noqa: E402

PY = [sys.executable, "-I"]
TZ = ZoneInfo("America/New_York")
OUT = common.out_dir("regressions_1")
FAIL = []
RUN = [0, 2, 3, 6, 8, 10, 12, 16, 18, 22, 24, 26, 27, 28]
H = lambda h, m: h * 60 + m  # noqa: E731
DATE = dt.date(2026, 12, 2)
T12 = "WEDNESDAY, 12/2"


def check(name, cond, info=""):
    print("%-4s %s %s" % ("ok" if cond else "FAIL", name, "" if cond else info))
    if not cond:
        FAIL.append(name)


# ------------------------------------------------------------------ synthetic parse + GTFS (as in test_owner_rule_edge_cases.py)
def fm(m):
    return "%02d:%02d" % (m // 60, m % 60)


def times_of(direction, t0, skip=()):
    return {st: t0 + RUN[i] for i, st in enumerate(D.ORDER[direction]) if st not in skip}


def row(direction, t0, hl=False, wrap=False):
    t = times_of(direction, t0)
    if wrap:   # parser v3 writes a row after midnight as 00:xx
        t = {k: v % 1440 for k, v in t.items()}
    return {"times": t, "hl": hl}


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


def schedule(recs, S):
    gone = {r["static"]["trip_id"] for r in recs if r.get("owner_act") in ("del", "del_add")}
    out = [(s["direction"], s["origin"], s["first"]) for s in S if s["trip_id"] not in gone]
    out += [(r["pdf"]["direction"], r["pdf"]["origin"], r["pdf"]["first"]) for r in recs
            if r.get("owner_act") in ("add", "del_add")]
    return sorted(out)


def notify_kinds(dec):
    return sorted(set(f["kind"] for f in dec.get("findings") or [] if f.get("notify")))


def deleted(recs):
    return sorted(r["static"]["trip_id"] for r in recs if r.get("owner_act") in ("del", "del_add"))


def added(recs):
    return sorted(r["pdf"]["first"] for r in recs if r.get("owner_act") in ("add", "del_add"))


BASE = [H(7, 0) + 12 * i for i in range(31)]                      # 07:00 .. 13:00 every 12 min, both directions
SPECIAL = [H(9, 30), H(9, 50), H(10, 10)]                         # replaces RailMe 09:36 .. 10:24
G = mk_gtfs("gtfs_base", railme(BASE) + railme(BASE, "eastbound"))
EXPECT_DEL = ["W%04d" % t for t in (H(9, 36), H(9, 48), H(10, 0), H(10, 12), H(10, 24))]


def wb_rows():
    return [row("westbound", t) for t in BASE if t <= H(9, 24)] + [row("westbound", t, hl=True) for t in SPECIAL] \
        + [row("westbound", t) for t in BASE if t >= H(10, 36)]


EB = ("eastbound", T12, [row("eastbound", t) for t in BASE])
dec0, g0 = evaluate(mk_parse([("westbound", T12, wb_rows()), EB]), G)
S0 = D.static_trips(g0, g0.active_services(DATE))
REF = schedule(dec0["_recs"], S0)
check("0 base: one highlighted WB block, trip updates, RailMe 09:36..10:24 deleted, no notification",
      dec0["mode"] == "trip_updates" and deleted(dec0["_recs"]) == EXPECT_DEL and not notify_kinds(dec0),
      (dec0["mode"], deleted(dec0["_recs"]), notify_kinds(dec0)))

# ---- 1: the skip gate compares exactly under owner
dec, _ = evaluate(mk_parse([("westbound", T12, [row("westbound", t) for t in BASE]), EB]), G)
check("1a PDF equal to RailMe in every printed time: skipped, reason says every printed time equal",
      dec["mode"] == "skip" and any("every printed time equal" in r for r in dec["reasons"]), (dec["mode"], dec["reasons"]))
one_min = [row("westbound", t + (1 if t in (H(9, 36), H(9, 48), H(10, 0)) else 0),
               hl=t in (H(9, 36), H(9, 48), H(10, 0))) for t in BASE]
dec, _ = evaluate(mk_parse([("westbound", T12, one_min), EB]), G)
check("1b three highlighted rows each 1 minute later than RailMe: published (3 deleted, 3 added), not skipped",
      dec["mode"] == "trip_updates" and deleted(dec["_recs"]) == ["W%04d" % t for t in (H(9, 36), H(9, 48), H(10, 0))]
      and added(dec["_recs"]) == sorted([H(9, 37), H(9, 49), H(10, 1)]), (dec["mode"], dec["reasons"][:2]))

# ---- 2: two printed WB tables with the same title, row numbers restarting at 1
rows = wb_rows()
cut = 16   # second table starts at 09:50 (inside the block)
parsed2 = mk_parse([("westbound", T12, rows[:cut]), ("westbound", T12, rows[cut:]), EB])
P2 = D.pdf_trips(parsed2)
rids = [D._rid(p) for p in P2]
check("2a row ids are unique across two same-title tables whose row numbers restart", len(set(rids)) == len(rids),
      len(rids) - len(set(rids)))
dec, g = evaluate(parsed2, G)
check("2b the split table publishes exactly the unsplit schedule, no notification",
      dec["mode"] == "trip_updates" and schedule(dec["_recs"], S0) == REF and not notify_kinds(dec),
      (dec["mode"], notify_kinds(dec)))

# ---- 3: the second table repeats the last (highlighted) row of the first
rep = rows[:cut] + [copy.deepcopy(rows[cut - 1])] + rows[cut:]
parsed3 = mk_parse([("westbound", T12, rows[:cut]), ("westbound", T12, rep[cut:]), EB])
dec, _ = evaluate(parsed3, G)
check("3 repeated join row (highlighted): counted once (schedule as unsplit) + notify owner_table_join_repeated_row",
      dec["mode"] == "trip_updates" and schedule(dec["_recs"], S0) == REF
      and "owner_table_join_repeated_row" in notify_kinds(dec), (dec["mode"], notify_kinds(dec)))

# ---- 4: the row after the block has its first two cells +50 min (key not correctable): order uncertain
typo = []
for r in wb_rows():
    if r["times"]["Lindenwold"] == H(10, 36) and not r["hl"]:
        r = copy.deepcopy(r)
        r["times"]["Lindenwold"] += 50
        r["times"]["Ashland"] += 50
    typo.append(r)
dec, _ = evaluate(mk_parse([("westbound", T12, typo), EB]), G)
check("4a out-of-order neighbour in a direction with highlighted rows: alert only + notify owner_keys_nonmonotonic",
      dec["mode"] == "alert_only" and "owner_keys_nonmonotonic" in notify_kinds(dec), (dec["mode"], notify_kinds(dec)))


def neighbour_typo(cells, plus=50):
    out = []
    for r in wb_rows():
        if r["times"]["Lindenwold"] == H(10, 36) and not r["hl"]:
            r = copy.deepcopy(r)
            for c in cells:
                r["times"][c] += plus
        out.append(r)
    return out


dec, _ = evaluate(mk_parse([("westbound", T12, neighbour_typo(["Ashland", "Woodcrest"])), EB]), G)
check("4b 2nd and 3rd cells of the neighbour off, first cell right: no key correction (majority of cells), "
      "published as the base case",
      dec["mode"] == "trip_updates" and schedule(dec["_recs"], S0) == REF
      and not (dec.get("scope") or {}).get("key_corrections"), (dec["mode"], notify_kinds(dec)))
dec, _ = evaluate(mk_parse([("westbound", T12, neighbour_typo(["Lindenwold"])), EB]), G)
check("4c one-cell typo in the neighbour's first cell: key corrected, still published (notify key_corrected)",
      dec["mode"] == "trip_updates" and schedule(dec["_recs"], S0) == REF
      and "owner_neighbour_key_corrected" in notify_kinds(dec) and len(dec["scope"].get("key_corrections") or []) == 1,
      (dec["mode"], notify_kinds(dec)))

# ---- 5: a highlighted block in a table that continues after midnight
LATE = [H(21, 0) + 12 * i for i in range(21)]                    # 21:00 .. 25:00 (01:00 next day)
GL = mk_gtfs("gtfs_late", railme(LATE) + railme(LATE, "eastbound"))
t1 = [row("westbound", t) for t in LATE if t < H(24, 0)]
t2 = [row("westbound", t, hl=t in (H(24, 24), H(24, 36)), wrap=True) for t in LATE if t >= H(24, 0)]
dec, _ = evaluate(mk_parse([("westbound", T12, t1), ("westbound", T12, t2),
                            ("eastbound", T12, [row("eastbound", t, wrap=t >= H(24, 0)) for t in LATE])]), GL)
check("5 highlighted rows in a table printed after midnight (00:xx): alert only + notify owner_table_after_midnight",
      dec["mode"] == "alert_only" and "owner_table_after_midnight" in notify_kinds(dec), (dec["mode"], notify_kinds(dec)))

# ---- 6: table title dates
for title, want in [("WEDNESDAY, 12/2/26", (12, 2)), ("WEDNESDAY, 12/2/2026", (12, 2)), ("WEDNESDAY, 12/2", (12, 2)),
                    ("WEDNESDAY, DECEMBER 2ND", (12, 2)), ("Sept. 5", (9, 5)), ("MONDAY through FRIDAY", None),
                    ("TRAINS 1/2/3/4", None)]:
    check("6a table_title_day(%r) -> %s" % (title, want), D.table_title_day(title)[0] == want,
          D.table_title_day(title))
dec, _ = evaluate(mk_parse([("westbound", "WEDNESDAY, 12/2/26", rows[:cut]),
                            ("westbound", "THURSDAY, 12/3/26", rows[cut:]), EB]), G)
check("6b two WB tables titled 12/2/26 and 12/3/26: alert only + notify owner_direction_tables_dates_differ",
      dec["mode"] == "alert_only" and "owner_direction_tables_dates_differ" in notify_kinds(dec),
      (dec["mode"], notify_kinds(dec)))

# ------------------------------------------------------------------ discovery (patco_discover.discover)
LIVE = open(common.LIVE_PAGE, encoding="latin-1").read()
UL = re.search(r"<UL>.*?</UL>", LIVE, re.S)
NOW = dt.datetime(2026, 12, 26, 18, 0, tzinfo=TZ)
PAGE_URL = "https://www.ridepatco.org/schedules/schedules.asp"


def page(items, timetable=None):
    h = LIVE[:UL.start()] + "<UL>\n" + "\n".join(items) + "\n</UL>" + LIVE[UL.end():]
    return h.replace("PATCO_Timetable_2025-12-01.pdf", timetable) if timetable else h


def disc(html, prev=None, now=NOW, **cfg):
    base = {"known_hosts": ["www.ridepatco.org", "www.drpa.org"]}
    base.update(cfg)
    return P.discover(html, PAGE_URL, now, {}, prev, base)


def codes(res, code):
    return [n["key"] for n in res["notifications"] if n["code"] == code and n["severity"] == "issue"]


ITEM = '<LI><A HREF="https://www.ridepatco.org/schedules/TW_2026-12-28.pdf">Monday, December 28, 2026</A>'
pg = page([ITEM], "PATCO_Timetable_2026-12-28.pdf")
SF = "patco_20251201_faresV2"
r1 = disc(page([ITEM]), static_folder=SF)
r2 = disc(pg, r1["state"], now=NOW + dt.timedelta(hours=1), static_folder=SF)
r3 = disc(pg, r2["state"], now=NOW + dt.timedelta(hours=2), static_folder=SF)
check("7a timetable newer than the RailMe folder: base_timetable_changed on every run, not only the first",
      len(codes(r2, "base_timetable_changed")) == 1 and codes(r3, "base_timetable_changed") == codes(r2, "base_timetable_changed"),
      (codes(r2, "base_timetable_changed"), codes(r3, "base_timetable_changed")))
check("7b timetable equal to the folder date (2025-12-01 vs patco_20251201...): no base issue",
      not codes(r1, "base_timetable_changed"), codes(r1, "base_timetable_changed"))
o2 = disc(pg, disc(page([ITEM]))["state"], now=NOW + dt.timedelta(hours=1))
o3 = disc(pg, o2["state"], now=NOW + dt.timedelta(hours=2))
check("7c without static_folder the old rule is kept (first sight only)",
      len(codes(o2, "base_timetable_changed")) == 1 and not codes(o3, "base_timetable_changed"),
      (codes(o2, "base_timetable_changed"), codes(o3, "base_timetable_changed")))
NH = '<LI><A HREF="https://cdn.patco-files.example/TW_2026-12-28.pdf">Monday, December 28, 2026</A>'
h1 = disc(page([NH]), sticky_new_hosts=True)
h2 = disc(page([NH]), h1["state"], now=NOW + dt.timedelta(hours=1), sticky_new_hosts=True)
n2 = disc(page([NH]), disc(page([NH]))["state"], now=NOW + dt.timedelta(hours=1))
check("7d sticky_new_hosts: a host outside the configured list stays an issue on later runs (old rule: first run only)",
      codes(h1, "new_host") == ["host:cdn.patco-files.example"] == codes(h2, "new_host") and not codes(n2, "new_host"),
      (codes(h1, "new_host"), codes(h2, "new_host"), codes(n2, "new_host")))
cutp = page([ITEM])
cutp = cutp[:int(len(cutp) * 0.9)]
t_on, t_off = disc(cutp, require_html_end=True), disc(cutp)
check("8a page without its end (no </html>): page_status truncated, not authoritative (with require_html_end)",
      t_on["page_status"] == "truncated" and t_on["authoritative"] is False and t_off["page_status"] != "truncated",
      (t_on["page_status"], t_off["page_status"]))
full = disc(page([ITEM]), require_html_end=True)
check("8b the complete live page is still authoritative with require_html_end", full["authoritative"] is True,
      full["page_status"])
for name, li in [("text only", "<LI>Monday, December 28, 2026 - special schedule"),
                 ("href #", '<LI><A HREF="#">Monday, December 28, 2026</A>'),
                 ("javascript:", '<LI><A HREF="javascript:void(0)">Monday, December 28, 2026</A>'),
                 ("no href", "<LI><A>Monday, December 28, 2026</A>"),
                 ("typo scheme", '<LI><A HREF="hhttps://www.ridepatco.org/schedules/TW_2026-12-28.pdf">'
                                 'Monday, December 28, 2026</A>')]:
    r = disc(page([ITEM.replace("12-28", "12-29").replace("December 28", "December 29").replace("Monday", "Tuesday"),
                   li]))
    check("9a dated item, %s: issue dated_item_without_link" % name, len(codes(r, "dated_item_without_link")) == 1,
          [n["code"] for n in r["notifications"]])
r = disc(page([ITEM, "<LI>Tuesday, December 1, 2026 - special schedule"]))
check("9b a past dated item without a link raises nothing", not codes(r, "dated_item_without_link"),
      codes(r, "dated_item_without_link"))
r = disc(page([ITEM]))
check("9c the live-page shape with a normal link raises no dated_item_without_link",
      not codes(r, "dated_item_without_link") and "dated_without_link" not in r, codes(r, "dated_item_without_link"))

# ------------------------------------------------------------------ fetch layer
class _Resp:
    def __init__(self, status, headers, body):
        self.status, self.headers, self._b = status, types.SimpleNamespace(items=lambda: headers.items()), body

    def read(self, n):
        b, self._b = self._b[:n], self._b[n:]
        return b


class _Opener:
    def __init__(self, resp):
        self.resp = resp

    def open(self, req, timeout=None):
        return self.resp


_ch = F._check_host
F._check_host = lambda url: None   # no DNS in a unit test
try:
    r = F.safe_get("https://www.ridepatco.org/x", opener=_Opener(_Resp(200, {"Content-Length": "100"}, b"x" * 60)))
    check("10a 200 with a body shorter than Content-Length: no body, error 'truncated transfer'",
          r["body"] is None and "truncated" in (r["error"] or ""), r)
    r = F.safe_get("https://www.ridepatco.org/x", opener=_Opener(_Resp(200, {"Content-Length": "60"}, b"x" * 60)))
    check("10b 200 with a body equal to Content-Length: body kept", r["body"] == b"x" * 60 and r["error"] is None, r)
    r = F.safe_get("https://www.ridepatco.org/x", opener=_Opener(_Resp(200, {}, b"x" * 60)))
    check("10c 200 without Content-Length: body kept", r["body"] == b"x" * 60, r)
finally:
    F._check_host = _ch
src = common.web("TW_2026-12-26.pdf")
dd = os.path.join(OUT, "pdf")
os.makedirs(dd)
raw = open(src, "rb").read()
open(os.path.join(dd, "cut98.pdf"), "wb").write(raw[:int(len(raw) * 0.98)])
open(os.path.join(dd, "full.pdf"), "wb").write(raw)
mc, mf = F.pdf_meta(os.path.join(dd, "cut98.pdf")), F.pdf_meta(os.path.join(dd, "full.pdf"))
check("11a a PDF cut at 98%: meta_error (no %%EOF), not usable", bool(mc.get("meta_error")) and "%%EOF" in mc["meta_error"]
      and not F.meta_usable(mc), mc.get("meta_error"))
check("11b the complete PDF: no meta_error, usable, a title", not mf.get("meta_error") and F.meta_usable(mf)
      and bool(mf.get("title")), {k: mf.get(k) for k in ("meta_error", "title")})

# ------------------------------------------------------------------ hourly helpers
check("12a safe_key percent-encodes whitespace and '>'",
      HR.safe_key("patco-special:2026-12-02:a.pdf + b.pdf>x") == "patco-special:2026-12-02:a.pdf%20+%20b.pdf%3Ex")
check("12b builder key parts are encoded the same way (safe_key_part)",
      B.safe_key_part("2026-12-02_WB.pdf + 2026-12-02_EB.pdf") == "2026-12-02_WB.pdf%20+%202026-12-02_EB.pdf")
keys = ["patco-special:2026-12-02:split_by_direction", HR.safe_key("patco-special:2026-12-03:a.pdf + b.pdf"),
        "patco-discovery:host:cdn.patco-files.example", "patco-special:2026-12-03:a.pdf + b.pdf"]
issues_json = json.dumps([{"number": i, "body": "text\n\nfirst seen x\n<!-- patco-key: %s -->" % k}
                          for i, k in enumerate(keys)])
jq = shutil.which("jq")
if jq:
    p = subprocess.run([jq, "-r", '.[] | [.number, (.body | capture("<!-- patco-key: (?<k>.+?) -->").k // "")] | @tsv'],
                       input=issues_json, capture_output=True, text=True)
    got = [ln.split("\t", 1)[1] for ln in p.stdout.splitlines()]
    check("12c the workflow's jq marker capture returns every key unchanged (new keys and a legacy key with spaces)",
          got == keys, got)
else:
    print("skip 12c (jq not installed)")
check("12d stage_of_key", [HR.stage_of_key(k) for k in ("patco-discovery:x", "patco-special:x", "patco-hourly:parse_failed:x",
                                                         "patco-hourly:builder_refused", "patco-hourly:combine_failed")]
      == ["discovery", "build", "parse", "build", "publish"])
nd, sd = os.path.join(OUT, "notif_out"), os.path.join(OUT, "notif_state")
os.makedirs(nd)
os.makedirs(sd)
E = lambda k, stage: {"key": k, "severity": "issue", "source": "t", "stage": stage, "kinds": ["k"], "title": k,  # noqa
                      "body": "b " + k}
d1 = HR.write_notifications(nd, sd, NOW, [E("patco-discovery:a", "discovery"), E("patco-special:b", "build"),
                                          E("patco-hourly:trip_updates_fallback", "publish")], [])
d2 = HR.write_notifications(nd, sd, NOW + dt.timedelta(hours=1), [], [], ran=("discovery", "parse"))
check("13a a run that stops after parse: the discovery key resolves, build and publish keys are carried open",
      [x["key"] for x in d2["resolved"]] == ["patco-discovery:a"]
      and sorted(x["key"] for x in d2["issues"] if x.get("carried") and x["status"] == "open")
      == ["patco-hourly:trip_updates_fallback", "patco-special:b"], d2)
d3 = HR.write_notifications(nd, sd, NOW + dt.timedelta(hours=2), [E("patco-special:b", "build")], [])
check("13b the next full run: the carried build key is 'open' (not new: no duplicate issue), the publish key resolves",
      [(x["key"], x["status"]) for x in d3["issues"]] == [("patco-special:b", "open")]
      and [x["key"] for x in d3["resolved"]] == ["patco-hourly:trip_updates_fallback"], d3)
check("13c first_seen survives the carry", [x["first_seen"] for x in d3["issues"]] == [NOW.isoformat()], d3["issues"])
check("14a rejected_dates maps validator lines to dates",
      HR.rejected_dates({"errors": 2, "error_lines": ["tu PATCO_SPECIAL_20261227_W_1710: times decrease",
                                                      "tu PATCO_20261226_DEL_W0936: x"]}) == ["2026-12-26", "2026-12-27"])
check("14b an error line without a date -> None (withhold all)",
      HR.rejected_dates({"errors": 2, "error_lines": ["tu PATCO_SPECIAL_20261227_W_1710: x", "header: bad"]}) is None)
check("14c more errors than printed lines -> None", HR.rejected_dates({"errors": 60, "error_lines": ["tu PATCO_20261226_x: y"]})
      is None)
check("14d no error -> []", HR.rejected_dates({"errors": 0, "error_lines": []}) == [])
site = os.path.join(OUT, "pages_root")   # not named site/, so it is never taken for a real published site folder
os.makedirs(os.path.join(site, "patco"))
open(os.path.join(site, "patco", "realtime.pb"), "wb").write(b"x")
ok0 = HR.site_extra_files(site)
open(os.path.join(site, "index.html"), "w").write("x")
os.makedirs(os.path.join(site, "patco", "work"))
ok1 = HR.site_extra_files(site)
check("15 site allowlist: only patco/realtime.pb passes; extra files and directories are listed",
      ok0 == [] and ok1 == ["index.html", "patco/work/"], (ok0, ok1))

# ------------------------------------------------------------------ combine: header.timestamp never moves backwards
cd = os.path.join(OUT, "combine")
os.makedirs(cd)


def feed(kind, text, ts=900, fv="patco_test"):
    m = rt.FeedMessage()
    m.header.gtfs_realtime_version = "2.0"
    m.header.incrementality = rt.FeedHeader.FULL_DATASET
    m.header.timestamp = ts
    m.header.feed_version = fv
    e = m.entity.add()
    if kind == "alert":
        e.id = "PATCO_20261227_ALERT_X"
        e.alert.informed_entity.add().agency_id = "PATCO"
        e.alert.header_text.translation.add(text=text, language="en")
    else:
        e.id = "PATCO_SPECIAL_20261227_W_1000"
        e.trip_update.trip.trip_id = "PATCO_SPECIAL_20261227_W_1000"
        e.trip_update.trip.start_date = "20261227"
    return m


def wr(m, name):
    p = os.path.join(cd, name)
    open(p, "wb").write(m.SerializeToString())
    return p


A, T = wr(feed("alert", "Special"), "a.pb"), wr(feed("tu", ""), "t.pb")


def combine(tag, now_ts, prev=None, state="s0.json", state_out=None):
    out, rep = os.path.join(cd, tag + ".pb"), os.path.join(cd, tag + ".json")
    cmd = PY + [common.COMBINE_FEEDS, "--alerts", A, "--trip-updates", T, "--out", out,
                "--state", os.path.join(cd, state), "--state-out", os.path.join(cd, state_out or tag + "_state.json"),
                "--now-ts", str(now_ts), "--report", rep] + (["--prev-feed", prev] if prev else [])
    p = subprocess.run(cmd, capture_output=True, text=True)
    m = rt.FeedMessage()
    m.ParseFromString(open(out, "rb").read())
    return p.returncode, m.header.timestamp, json.load(open(rep))


rc, ts0, _ = combine("first", 1000, state="s0.json", state_out="s0.json")
X = rt.FeedMessage()
X.ParseFromString(open(os.path.join(cd, "first.pb"), "rb").read())
Y = copy.deepcopy(X)
Y.header.timestamp = 2000
Y.entity[0].alert.header_text.translation[0].text = "Other content"
X2000 = copy.deepcopy(X)
X2000.header.timestamp = 2000
rc1, ts1, rep1 = combine("older_state", 1500, prev=wr(Y, "y_live.pb"))
rc2, ts2, rep2 = combine("same_as_live", 1500, prev=wr(X2000, "x_live.pb"))
rc3, ts3, rep3 = combine("state_only", 1500)
check("16a first publish: timestamp = now", rc == 0 and ts0 == 1000, (rc, ts0))
check("16b content equals the (older) state but a newer, different file is live: new timestamp above the live one",
      rc1 == 0 and ts1 == 2001 and rep1["content_changed"] is True, (rc1, ts1, rep1.get("timestamp_rule")))
check("16c content equals the live file, now behind it: heartbeat = live + 1, content_changed false",
      rc2 == 0 and ts2 == 2001 and rep2["content_changed"] is False, (rc2, ts2))
check("16d content equals the state, now ahead of it: heartbeat = now, content_changed false",
      rc3 == 0 and ts3 == 1500 and rep3["content_changed"] is False, (rc3, ts3))
p_eq = HR.combined_checks(os.path.join(cd, "first.pb"), 1000, "patco_test")[0]   # first.pb has timestamp 1000
p_lt = HR.combined_checks(os.path.join(cd, "first.pb"), 999, "patco_test")[0]
check("16e combined_checks: a timestamp equal to the previous one is a problem (the heartbeat always moves it)",
      any("timestamp" in p for p in p_eq) and not any("timestamp" in p for p in p_lt), (p_eq, p_lt))

# ------------------------------------------------------------------ header.feed_version must name the folder
probs_bad = HR.combined_checks(os.path.join(cd, "first.pb"), None, "patco_other")[0]
probs_ok = HR.combined_checks(os.path.join(cd, "first.pb"), None, "patco_test")[0]
check("17 combined_checks: trip updates with header.feed_version != the RailMe folder is a problem",
      any("feed_version" in p for p in probs_bad) and not any("feed_version" in p for p in probs_ok), (probs_bad, probs_ok))

print("ALL OK" if not FAIL else "FAILED: %s" % FAIL)
sys.exit(1 if FAIL else 0)
