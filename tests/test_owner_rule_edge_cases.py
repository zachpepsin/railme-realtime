#!/usr/bin/env python3
"""Edge cases of the owner rule (--policy owner) in patco_special_diff.py / patco_build_feed.py.

run:  python -I tests/test_owner_rule_edge_cases.py        (writes under tests/_out/owner_rule_edge_cases/)

Synthetic inputs built in code: parse JSON in the shape parser v3 writes, and small RailMe-like static GTFS folders
written under tests/_out/owner_rule_edge_cases/gtfs_* (loaded with the builder's own D.Gtfs, so pdf_trips /
static_trips / classify / evaluate_item / build_alert run unchanged). The CLI cases run patco_build_feed.py in a child
process into tests/_out/owner_rule_edge_cases/cli/<case>. Deterministic: no randomness, no clock (--now is given).
What this proves, by section:
  1  a typo in the first cell of a neighbour row: its key is corrected from the next stations and the result equals
     the clean PDF; a real slow zone is never "corrected"; out-of-order keys are notified; an unpaired neighbour is
     notified; the half-gap pairing rule (e) is unchanged
  2  the alert covers every deleted RailMe train (the window is widened when deletions fall outside the block, and a
     deleted train outside every window turns the date into a whole-day alert-only notice)
  3  a direction printed in two tables (same title, "(continued)", interleaved rows) is one sequence; tables of one
     direction with different dates or weekdays are not merged (alert only)
  4  one-direction PDFs, and an EB-only + WB-only pair listed for one date (split pair), give the same result as the
     two-direction PDF; the build CLI handles the pair, and two WB-only PDFs stay a conflict
Two checks (1g, 3d) run the earlier rule code (fixtures/old_code/) on the same inputs, to record what
the old code got wrong there.
"""
import copy
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common  # noqa: E402  (puts patco/ on sys.path)
import patco_special_diff as D  # noqa: E402
import patco_build_feed as B  # noqa: E402
from google.transit import gtfs_realtime_pb2 as rt  # noqa: E402

OUT = common.out_dir("owner_rule_edge_cases")
RUN = [0, 2, 3, 6, 8, 10, 12, 16, 18, 22, 24, 26, 27, 28]   # running minutes from the first station, both directions
FAIL = []
H = lambda h, m: h * 60 + m  # noqa: E731
DATE = dt.date(2026, 12, 2)
WBT, EBT = "WEDNESDAY, 12/2", "WEDNESDAY, 12/2"
os.makedirs(OUT, exist_ok=True)


def fm(m):
    return "%02d:%02d" % (m // 60, m % 60)


def check(name, cond, info=""):
    print("%-4s %s %s" % ("ok" if cond else "FAIL", name, info if not cond else ""))
    if not cond:
        FAIL.append(name)


# ------------------------------------------------------------------ builders
def times_of(direction, t0, skip=(), slow=None, cell=None):
    """{station: minutes}; slow=(station, +min): every station after it is later; cell=(station, minutes) overrides."""
    order = D.ORDER[direction]
    out = {}
    for i, st in enumerate(order):
        if st in skip:
            continue
        t = t0 + RUN[i]
        if slow and i > order.index(slow[0]):
            t += slow[1]
        out[st] = t
    if cell:
        out[cell[0]] = cell[1]
    return out


def row(direction, t0, hl=False, **kw):
    return {"times": times_of(direction, t0, **kw), "hl": hl}


def mk_parse(tables, date=DATE, src="synthetic.pdf", **kw):
    """tables: [(direction, title, rows)]; rows: dicts {times, hl, partial?, row?} in printed order."""
    dirs = []
    for direction, title, rows in tables:
        trips = []
        for i, r in enumerate(rows, 1):
            trips.append({"row": r.get("row", i), "times": {st: (fm(r["times"][st]) if st in r["times"] else None)
                                                            for st in D.ORDER[direction]},
                          "highlighted": bool(r.get("hl")), "partial_highlight": bool(r.get("partial")),
                          "skipped": [], "missing": []})
        dirs.append({"direction": direction, "table": title, "trips": trips})
    p = {"source_file": src, "title": src, "service_date": date.isoformat(), "confidence": "high",
         "agreement": {"agree": True, "disagreement_count": 0}, "human_check": False, "parse_flags": [],
         "warnings": [], "legends": [], "directions": dirs}
    p.update(kw)
    return p


def mk_gtfs(name, trips, blank=()):
    """trips: [(trip_id, direction, {station: minutes})]; blank: dates without service (calendar_dates removal)."""
    path = os.path.join(OUT, name)
    shutil.rmtree(path, ignore_errors=True)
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
    w("calendar_dates.txt", ["service_id", "date", "exception_type"], [["ALL", d.strftime("%Y%m%d"), 2] for d in blank])
    w("trips.txt", ["route_id", "service_id", "trip_id", "trip_headsign", "direction_id", "shape_id"],
      [["1", "ALL", tid, "x", 0 if d == "westbound" else 1, "SH_%s" % d[0]] for tid, d, _ in trips])
    st_rows = []
    for tid, d, tm in trips:
        for seq, st in enumerate([s for s in D.ORDER[d] if s in tm], 1):
            hh = "%02d:%02d:00" % (tm[st] // 60, tm[st] % 60)
            st_rows.append([tid, hh, hh, sid[st], seq])
    w("stop_times.txt", ["trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence"], st_rows)
    return path


def railme(t0s, direction="westbound", prefix=None):
    pre = prefix or direction[0].upper()
    return [("%s%04d" % (pre, t), direction, times_of(direction, t)) for t in t0s]


def bargs(**kw):
    a = types.SimpleNamespace(parse_v3=True, tol=1, retime_max=3, scope="band", owner_rule=True, policy="owner",
                              publish_tol=0, alerts_only=False, feed_data_folder=None, static_version="synthetic",
                              lead_hours=None, agency_id="PATCO", route_id="1", no_agency_entity_for_directional=False,
                              reflected_text=False, schedules_url="https://www.ridepatco.org/schedules/schedules.asp")
    a.__dict__.update(kw)
    return a


def evaluate(parsed, gdir, date=DATE, url="https://www.ridepatco.org/schedules/2026-12-02.pdf", item=None):
    g = D.Gtfs(gdir)
    it = item or {"url": url, "link_text": None, "date": date, "label": None}
    dec = B.evaluate_item(it, parsed, g, None, bargs(), [it["url"]])
    return dec, g


def analyse(parsed, gdir, date=DATE):
    """owner_analysis on the real pdf_trips / static_trips of a synthetic parse + GTFS folder."""
    g = D.Gtfs(gdir)
    S = D.static_trips(g, g.active_services(date))
    P = D.pdf_trips(parsed)
    recs = D.classify(P, S, 1, 3)
    sc = D.owner_analysis(parsed, P, S, recs, 0)
    return P, S, recs, sc


def schedule(recs, S):
    """published = RailMe - DELETED + NEW, as sorted (direction, origin, first)."""
    gone = {r["static"]["trip_id"] for r in recs if r.get("owner_act") in ("del", "del_add")}
    out = [(s["direction"], s["origin"], s["first"]) for s in S if s["trip_id"] not in gone]
    out += [(r["pdf"]["direction"], r["pdf"]["origin"], r["pdf"]["first"]) for r in recs
            if r.get("owner_act") in ("add", "del_add")]
    return sorted(out)


def kinds(fl, notify=None):
    return sorted(f["kind"] for f in fl if notify is None or bool(f.get("notify")) == notify)


def deleted(recs):
    return sorted(r["static"]["trip_id"] for r in recs if r.get("owner_act") in ("del", "del_add"))


# ------------------------------------------------------------------ the base scenario (12-02-like WB block)
BASE = [H(7, 0) + 12 * i for i in range(31)]          # RailMe WB and EB every 12 min, 07:00 .. 13:00
PAD = [H(13, 0) + 12 * i for i in range(20)]           # 20 identical rows/trains 13:00 .. 16:48 (row-count gate)
SPECIAL = [H(9, 30), H(9, 50), H(10, 10)]             # highlighted block replaces 09:36 .. 10:24
G_BASE = mk_gtfs("gtfs_base", railme(BASE) + railme(BASE, "eastbound"))


def wb_rows(n_override=None):
    """PDF WB rows: RailMe times, block 09:30/09:50/10:10 highlighted instead of 09:36..10:24; P 09:24, N 10:36."""
    rows = [row("westbound", t) for t in BASE if t <= H(9, 24)] + [row("westbound", t, hl=True) for t in SPECIAL] \
        + [row("westbound", t) for t in BASE if t >= H(10, 36)]
    if n_override:
        rows = [n_override(r) for r in rows]
    return rows


def eb_rows():
    return [row("eastbound", t) for t in BASE]


EXPECT_DEL = ["W%04d" % t for t in (H(9, 36), H(9, 48), H(10, 0), H(10, 12), H(10, 24))]
P0 = mk_parse([("westbound", WBT, wb_rows()), ("eastbound", EBT, eb_rows())])
_, S0, recs0, sc0 = analyse(P0, G_BASE)
REF = schedule(recs0, S0)
check("0a base scenario: RailMe 09:36..10:24 deleted, block added, no key correction, no notification",
      deleted(recs0) == EXPECT_DEL and sc0["pdf_added"] == 3 and not sc0.get("key_corrections")
      and not kinds(sc0["findings"], True), (deleted(recs0), sc0["findings"]))

# ------------------------------------------------------------------ 1. robust neighbour keys (first-cell typo in a neighbour row)


def typo_n(r, val=H(11, 26)):
    if r["times"]["Lindenwold"] == H(10, 36) and not r["hl"]:
        r = copy.deepcopy(r)
        r["times"]["Lindenwold"] = val
    return r


P1 = mk_parse([("westbound", WBT, wb_rows(typo_n)), ("eastbound", EBT, eb_rows())])
_, S1, recs1, sc1 = analyse(P1, G_BASE)
kc = sc1.get("key_corrections") or []
NROW = sum(1 for t in BASE if t <= H(9, 24)) + len(SPECIAL) + 1   # printed row of N
check("1a order kept: N row Lindenwold printed 11:26 (Ashland/Woodcrest imply 10:36): key corrected to 10:36",
      [(x["row"], x["printed"], x["key"], x["neighbour"]) for x in kc] == [(NROW, "11:26", "10:36", True)], kc)
check("1b ... N paired with RailMe 10:36 (nearest, 0 min) and kept; deletions = base scenario; schedule = base",
      deleted(recs1) == EXPECT_DEL and schedule(recs1, S1) == REF
      and sc1["neighbours"]["nearest"] == [{"direction": "westbound", "row": NROW, "railme_trip": "W0636",
                                            "delta_min": 0}], (deleted(recs1), sc1["neighbours"]))
check("1c ... notifications owner_neighbour_key_corrected and owner_keys_nonmonotonic (11:26 -> 10:48 in printed order)",
      kinds(sc1["findings"], True) == ["owner_keys_nonmonotonic", "owner_neighbour_key_corrected"], sc1["findings"])
check("1d ... the typo row is not published (non-highlighted), the block rows are published as printed",
      sorted(r["pdf"]["first"] for r in recs1 if r["owner_act"] in ("add", "del_add")) == SPECIAL)
# re-sorted: the parser/PDF puts the typo row where its printed first cell says (after 11:24)
rs = sorted(wb_rows(typo_n), key=lambda r: r["times"]["Lindenwold"])
P1r = mk_parse([("westbound", WBT, rs), ("eastbound", EBT, eb_rows())])
_, S1r, recs1r, sc1r = analyse(P1r, G_BASE)
check("1e re-sorted (typo row printed after 11:24): ordered back by robust key, N again; schedule = base",
      schedule(recs1r, S1r) == REF and deleted(recs1r) == EXPECT_DEL, (deleted(recs1r), sc1r["neighbours"]))
check("1f ... notifications: key corrected + non-monotonic (robust keys go back in printed order)",
      kinds(sc1r["findings"], True) == ["owner_keys_nonmonotonic", "owner_neighbour_key_corrected"]
      and sc1r["nonmonotonic_keys"][0]["keys_as_printed"] == ["11:24", "11:26"], sc1r.get("nonmonotonic_keys"))
# the earlier rule code on the same input, for the record (a verbatim copy in fixtures/old_code/)
import importlib.util  # noqa: E402
spec = importlib.util.spec_from_file_location("diff_earlier", os.path.join(common.OLD_CODE,
                                                                          "patco_special_diff_earlier.py"))
D0 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(D0)
Pp, Sp = D0.pdf_trips(P1), D0.static_trips(D0.Gtfs(G_BASE), D0.Gtfs(G_BASE).active_services(DATE))
rp = D0.classify(Pp, Sp, 1, 3)
scp = D0.owner_analysis(P1, Pp, Sp, rp, 0)
check("1g (reference) the earlier rule code on 1a: N unpaired, 5 real RailMe trains 10:36..11:24 also deleted, info only",
      len(deleted(rp)) == 10 and kinds(scp["findings"], True) == [], (deleted(rp), kinds(scp["findings"])))

# slow zone after Broadway (+4 min) on the N row and on the block rows: never corrected
def slow(r):
    if r["hl"] or r["times"]["Lindenwold"] == H(10, 36):
        t0 = r["times"]["Lindenwold"]
        return dict(r, times=times_of("westbound", t0, slow=("Broadway", 4)))
    return r


P3 = mk_parse([("westbound", WBT, wb_rows(slow)), ("eastbound", EBT, eb_rows())])
_, S3, recs3, sc3 = analyse(P3, G_BASE)
check("1h slow zone +4 after Broadway on N and the block rows: no key correction, no key notification",
      not sc3.get("key_corrections") and "owner_neighbour_key_corrected" not in kinds(sc3["findings"])
      and "owner_keys_nonmonotonic" not in kinds(sc3["findings"]), sc3.get("key_corrections"))
check("1i ... N (differs from RailMe after Broadway) pairs RailMe 10:36 by nearest (0 min), deletions = base",
      deleted(recs3) == EXPECT_DEL and sc3["neighbours"]["nearest"][0]["delta_min"] == 0, sc3["neighbours"])
# documented limitation: a slow zone between the 1st and 2nd station of a neighbour row looks like a first-cell typo
P3b = mk_parse([("westbound", WBT, wb_rows(lambda r: dict(r, times=times_of("westbound", H(10, 36),
                                                                              slow=("Lindenwold", 4)))
                                          if r["times"]["Lindenwold"] == H(10, 36) else r)),
                ("eastbound", EBT, eb_rows())])
_, S3b, recs3b, sc3b = analyse(P3b, G_BASE)
check("1j limitation: slow zone right after the origin on N (+4 from Ashland on): key moved to 10:40 and notified, "
      "result still = base (RailMe 10:36 paired at -4)",
      [x["key"] for x in sc3b.get("key_corrections") or []] == ["10:40"] and deleted(recs3b) == EXPECT_DEL
      and "owner_neighbour_key_corrected" in kinds(sc3b["findings"], True), (sc3b.get("key_corrections"),
                                                                              deleted(recs3b)))
# small first-cell typo (+2): inside the tolerance, nearest pairing handles it
P4 = mk_parse([("westbound", WBT, wb_rows(lambda r: typo_n(r, H(10, 38)))), ("eastbound", EBT, eb_rows())])
_, S4, recs4, sc4 = analyse(P4, G_BASE)
check("1k first-cell typo of +2 min (= KEY_FIX_TOL): not corrected; N pairs RailMe 10:36 by nearest (-2); schedule = base",
      not sc4.get("key_corrections") and schedule(recs4, S4) == REF and sc4["neighbours"]["nearest"][0]["delta_min"] == -2,
      (sc4.get("key_corrections"), sc4["neighbours"]))
# first cell and 2nd station both wrong (the two reference stations disagree): no correction


def two_typos(r):
    r = typo_n(r)
    if r["times"]["Lindenwold"] == H(11, 26):
        r["times"]["Ashland"] = H(11, 0)
    return r


P5 = mk_parse([("westbound", WBT, wb_rows(two_typos)), ("eastbound", EBT, eb_rows())])
_, S5, recs5, sc5 = analyse(P5, G_BASE)
check("1l first cell and Ashland both off (Ashland and Woodcrest disagree): no correction, non-monotonic notified",
      not sc5.get("key_corrections") and "owner_keys_nonmonotonic" in kinds(sc5["findings"], True), sc5.get("key_corrections"))
# non-monotonic printed order (two whole rows swapped, away from the block): notified, result unchanged
rows6 = wb_rows()
rows6[1], rows6[2] = rows6[2], rows6[1]
P6 = mk_parse([("westbound", WBT, rows6), ("eastbound", EBT, eb_rows())])
_, S6, recs6, sc6 = analyse(P6, G_BASE)
check("1m two whole rows printed out of order (07:24 before 07:12): owner_keys_nonmonotonic notified, no key "
      "correction, schedule = base", kinds(sc6["findings"], True) == ["owner_keys_nonmonotonic"]
      and not sc6.get("key_corrections") and schedule(recs6, S6) == REF, sc6["findings"])
# unpaired neighbour -> notification (the input of test_owner_rule.py 3b)
G7 = mk_gtfs("gtfs_unpaired", railme([H(9, 0), H(9, 9), H(9, 35), H(10, 0)]))
P7 = mk_parse([("westbound", WBT, [row("westbound", H(9, 0)), row("westbound", H(9, 20)),
                                   row("westbound", H(9, 40), hl=True), row("westbound", H(10, 0))])])
_, S7, recs7, sc7 = analyse(P7, G7)
f7 = [f for f in sc7["findings"] if f["kind"] == "owner_neighbour_unpaired"]
check("1n unpaired neighbour (09:20, nearest RailMe 09:09 past the half gap): owner_neighbour_unpaired notifies",
      sc7["neighbours"]["unpaired"] == [{"direction": "westbound", "row": 2}] and f7 and f7[0]["notify"] is True,
      sc7["findings"])
# rule (e) unchanged: exact twins first, nearest within half the printed gap (inclusive)
G8 = mk_gtfs("gtfs_half", railme([H(9, 0), H(9, 10), H(9, 35), H(10, 0)]))
_, _, _, sc8 = analyse(P7, G8)
check("1o rule (e) unchanged: X 09:20 pairs RailMe 09:10 at exactly half the 20-min gap (-10)",
      [(x["row"], x["delta_min"]) for x in sc8["neighbours"]["nearest"]] == [(2, -10)], sc8["neighbours"])

# ------------------------------------------------------------------ 2. alert-coverage invariant
G21 = mk_gtfs("gtfs_cover1", railme([H(6, 0), H(7, 0), H(8, 0), H(8, 30), H(9, 40), H(10, 0)] + PAD))
P21 = mk_parse([("westbound", WBT, [row("westbound", H(6, 0)), row("westbound", H(9, 0), hl=True),
                                    row("westbound", H(9, 20), hl=True), row("westbound", H(9, 40)),
                                    row("westbound", H(10, 0))] + [row("westbound", t) for t in PAD])])
dec21, _ = evaluate(P21, G21)
check("2a deletions inside a table that end before the block (07:00, 08:00, 08:30 between P 06:00 and the 09:00 "
      "block): window widened to 07:00 .. 09:48", dec21["windows"]["westbound"] == [(H(7, 0), H(9, 48))]
      and dec21["mode"] == "trip_updates" and not dec21["whole_day"], dec21["windows"])
dl21 = [r["static"] for r in dec21["_recs"] if r.get("owner_act") in ("del", "del_add")]
pre21 = [(H(9, 0), H(9, 48))]
check("2b coverage check: the block-only window of the earlier rule code (09:00 .. 09:48) leaves 3 deletions outside; the widened window none",
      len(D.owner_alert_coverage({"westbound": pre21}, dl21, False)) == 3
      and D.owner_alert_coverage(dec21["windows"], dl21, False) == []
      and "owner_alert_coverage_violation" not in kinds(dec21["findings"]), [s["trip_id"] for s in dl21])
G22 = mk_gtfs("gtfs_cover2", railme([H(8, 0), H(9, 0), H(10, 0), H(11, 0), H(12, 0)] + PAD))
P22 = mk_parse([("westbound", WBT, [row("westbound", H(8, 0)), row("westbound", H(8, 30), hl=True),
                                    row("westbound", H(12, 0))] + [row("westbound", t) for t in PAD])])
dec22, _ = evaluate(P22, G22)
check("2c deletions after the block inside a table (09:00..11:00 before N 12:00): window 08:30 .. 11:28",
      dec22["windows"]["westbound"] == [(H(8, 30), H(11, 28))], dec22["windows"])
dec23, _ = evaluate(P0, G_BASE)
check("2d base scenario: interior deletions overlap the block window, not widened (09:30 .. 10:38)",
      dec23["windows"]["westbound"] == [(H(9, 30), H(10, 38))] and not any("widened" in x for x in dec23["reasons"]),
      dec23["windows"])
saved = D.owner_alert_coverage
try:
    D.owner_alert_coverage = lambda w, dl, wd: [s for s in dl][:1]       # simulate a window bug
    dec24, _ = evaluate(P0, G_BASE)
finally:
    D.owner_alert_coverage = saved
check("2e hard self-check: a deleted train outside every window -> alert only, whole-day, notify "
      "owner_alert_coverage_violation", dec24["mode"] == "alert_only" and dec24["whole_day"]
      and "owner_alert_coverage_violation" in kinds(dec24["findings"], True), (dec24["mode"], dec24["findings"]))
# whole-day alert: impact end also covers the last deleted RailMe arrival
G25 = mk_gtfs("gtfs_late", railme(BASE + [H(24, 40)]))
P25 = mk_parse([("westbound", WBT, [row("westbound", t) for t in BASE[:-1]])])   # no highlight, no 13:00 row
dec25, _ = evaluate(P25, G25)
feed = rt.FeedMessage()
B.build_alert(feed, dec25, bargs(), B.posix(DATE, 0))
imp = feed.entity[0].alert.impact_period[0]
check("2f no-highlight WB PDF (whole day; RailMe 13:00 and 24:40 deleted): impact ends at the 24:40 train's arrival 25:08",
      dec25["whole_day"] and imp.end == B.posix(DATE, H(24, 40) + 28) and dec25["_owner_del_last"] == H(25, 8),
      (D.fmt_min((imp.end - B.service_base(DATE)) // 60)))
P26 = mk_parse([("westbound", WBT, [row("westbound", H(5, 0), hl=True), row("westbound", H(9, 0)),
                                    row("westbound", H(23, 30), hl=True)])])
dec26, _ = evaluate(P26, mk_gtfs("gtfs_span", railme([H(5, 0), H(9, 0), H(23, 0)])))
check("2g whole-day rule kept: block windows spanning >= 18 h -> whole-day alert", dec26["whole_day"] is True)

# ------------------------------------------------------------------ 3. one sequence per direction (a direction printed in two tables)
wr = [dict(r, row=i + 1) for i, r in enumerate(wb_rows())]   # printed row numbers kept across the split (3a)
wr0 = wb_rows()
cut = next(i for i, r in enumerate(wr) if r["times"]["Lindenwold"] == H(10, 10)) + 1   # right after the block
for nm, t2 in (("3a split right after the block, same table name", WBT),
               ("3b split right after the block, new name 'WEDNESDAY, 12/2 (continued)'", WBT + " (continued)"),
               ("3c split, second table without a date in its title ('(continued)')", "(continued)")):
    two = (wr[:cut], wr[cut:]) if t2 == WBT else (wr0[:cut], wr0[cut:])
    Px = mk_parse([("westbound", WBT, two[0]), ("westbound", t2, two[1]), ("eastbound", EBT, eb_rows())])
    _, Sx, rx, scx = analyse(Px, G_BASE)
    ok = schedule(rx, Sx) == REF and deleted(rx) == EXPECT_DEL and not scx.get("merge_blocked")
    if t2 != WBT:
        ok = ok and scx.get("tables_merged") == ["westbound"] and "owner_tables_merged" in kinds(scx["findings"], False)
    check(nm + ": concatenated, schedule = unsplit", ok, (deleted(rx), scx.get("tables_merged")))
# the earlier rule code on the 3b input, for the record
Px = mk_parse([("westbound", WBT, wr0[:cut]), ("westbound", WBT + " (continued)", wr0[cut:]), ("eastbound", EBT, eb_rows())])
Pp = D0.pdf_trips(Px)
rp = D0.classify(Pp, Sp, 1, 3)
D0.owner_analysis(Px, Pp, Sp, rp, 0)
check("3d (reference) the earlier rule code on 3b: N side open, every later RailMe WB train deleted too",
      len(deleted(rp)) > len(EXPECT_DEL) + 10, len(deleted(rp)))
# interleaved tables (second table's rows fall between the first's): ordered by key
odd, even = wr0[0::2], wr0[1::2]
Pi = mk_parse([("westbound", WBT, odd), ("westbound", WBT + " (continued)", even), ("eastbound", EBT, eb_rows())])
_, Si, ri, sci = analyse(Pi, G_BASE)
check("3e two interleaved WB tables (alternate rows): merged by key, schedule = unsplit",
      schedule(ri, Si) == REF and deleted(ri) == EXPECT_DEL, deleted(ri))
Pd = mk_parse([("westbound", WBT, wr0[:cut]), ("westbound", "THURSDAY, 12/3", wr0[cut:]), ("eastbound", EBT, eb_rows())])
decd, _ = evaluate(Pd, G_BASE)
check("3f WB tables titled 12/2 and 12/3: not merged; alert only, whole-day, notify owner_direction_tables_dates_differ",
      decd["mode"] == "alert_only" and decd["whole_day"] and decd["scope"].get("merge_blocked")
      and "owner_direction_tables_dates_differ" in kinds(decd["findings"], True), (decd["mode"], decd["reasons"][-2:]))
check("3g table_title_day: 'WEDNESDAY, 12/2' / 'MONDAY through FRIDAY' / 'SATURDAY, DECEMBER 5' / '(continued)'",
      [D.table_title_day(x) for x in ("WEDNESDAY, 12/2", "MONDAY through FRIDAY", "SATURDAY, DECEMBER 5", "(continued)")]
      == [((12, 2), ("WEDNESDAY",)), (None, ("MONDAY", "FRIDAY")), ((12, 5), ("SATURDAY",)), (None, ())])
Pw = mk_parse([("westbound", "MONDAY through FRIDAY", wr0[:cut]), ("westbound", "SATURDAY", wr0[cut:]),
               ("eastbound", EBT, eb_rows())])
decw, _ = evaluate(Pw, G_BASE)
check("3h WB tables 'MONDAY through FRIDAY' and 'SATURDAY' (different weekdays): not merged, alert only",
      decw["mode"] == "alert_only" and decw["scope"].get("merge_blocked"), decw["mode"])

# ------------------------------------------------------------------ 4. one-direction PDFs and split pairs
PE = mk_parse([("eastbound", EBT, [row("eastbound", t) for t in BASE if t <= H(9, 24)]
                + [row("eastbound", t, hl=True) for t in SPECIAL] + [row("eastbound", t) for t in BASE if t >= H(10, 36)])])
decE, gE = evaluate(PE, G_BASE)
SE = D.static_trips(gE, gE.active_services(DATE))
delE = deleted(decE["_recs"])
check("4a EB-only PDF: trip updates published (no 20-trip gate on the absent WB), EB block rule applied",
      decE["mode"] == "trip_updates" and delE == ["E%04d" % int(x[1:]) for x in EXPECT_DEL], (decE["mode"], delE))
check("4b ... WB stays exactly RailMe (no WB trip deleted or added), alert directional (EB windows only)",
      not any(t.startswith("W") for t in delE) and all(r["pdf"]["direction"] == "eastbound" for r in decE["_recs"]
                                                      if r.get("owner_act") in ("add", "del_add"))
      and decE["windows"]["westbound"] == [] and decE["windows"]["eastbound"], decE["windows"])
PW = mk_parse([("westbound", WBT, wb_rows())])
decW, _ = evaluate(PW, G_BASE)
check("4c WB-only PDF: trip updates, WB block rule applied, EB untouched",
      decW["mode"] == "trip_updates" and deleted(decW["_recs"]) == EXPECT_DEL, deleted(decW["_recs"]))
PWsmall = mk_parse([("westbound", WBT, wb_rows()[:12])])
decWs, _ = evaluate(PWsmall, G_BASE)
check("4d a present direction with < 20 rows is still gated (alert only)", decWs["mode"] == "alert_only"
      and any("only 12 PDF trips" in x for x in decWs["reasons"]), decWs["reasons"])
# split pair: EB-only + WB-only PDFs for one date == the two-direction PDF
ue, uw = "https://www.ridepatco.org/schedules/2026-12-02_EB.pdf", "https://www.ridepatco.org/schedules/2026-12-02_WB.pdf"
PEonly = mk_parse([("eastbound", EBT, eb_rows())], src="2026-12-02_EB.pdf")
PWonly = mk_parse([("westbound", WBT, wb_rows())], src="2026-12-02_WB.pdf")
items = [{"url": ue, "link_text": "December 2, 2026 EB", "date": DATE, "label": None},
         {"url": uw, "link_text": "December 2, 2026 WB", "date": DATE, "label": None}]
it_m, p_m = B.split_pair_item(items, [PEonly, PWonly])
dec_m, gm = evaluate(p_m, G_BASE, item=it_m)
Sm = D.static_trips(gm, gm.active_services(DATE))
check("4e split pair (EB-only + WB-only listed for one date): one item, trip updates, schedule = two-direction PDF",
      it_m is not None and dec_m["mode"] == "trip_updates" and schedule(dec_m["_recs"], Sm) == REF
      and dec_m["file"]["base"] == "2026-12-02_WB.pdf + 2026-12-02_EB.pdf", (dec_m["mode"], dec_m["reasons"][:3]))
it_m2, p_m2 = B.split_pair_item(items[::-1], [PWonly, PEonly])
check("4f merge is order-independent (WB tables first either way)", json.dumps(p_m2, sort_keys=True, default=str)
      == json.dumps(p_m, sort_keys=True, default=str) and it_m2["urls"] == it_m["urls"])
check("4g both files WB: not a split pair (None + reason) -> the caller keeps the conflict path",
      B.split_pair_item(items, [PWonly, PWonly])[0] is None and B.merge_parsed_pair(PWonly, PWonly)[0] is None)
bad = dict(PEonly, agreement={"agree": False, "disagreement_count": 3})
it_b, p_b = B.split_pair_item(items, [bad, PWonly])
dec_b, _ = evaluate(p_b, G_BASE, item=it_b)
check("4h split pair whose EB parse readings disagree: alert only + human check",
      dec_b["mode"] == "alert_only" and dec_b["human_check"], dec_b["reasons"][:2])
items_d = [dict(items[0], url=ue.replace("12-02", "12-03")), items[1]]
it_d, p_d = B.split_pair_item(items_d, [PEonly, PWonly])
dec_d, _ = evaluate(p_d, G_BASE, item=it_d)
# the file-name date 12-03 disagrees with the listing, so the shared date rule (patco_dates.decide_service_date)
# publishes an alert on the link-text date 12-02, no trip updates
check("4i split pair where the EB file name says 12-03: date disagreement -> alert only on the link date, no TU",
      dec_d["mode"] == "alert_only" and any("conflict_alert_only" in r for r in dec_d["reasons"]), dec_d["reasons"][:2])
# blanked RailMe date, one direction missing
G_BL = mk_gtfs("gtfs_blank", railme(BASE) + railme(BASE, "eastbound"), blank=[DATE])
decBl, _ = evaluate(PW, G_BL)
check("4j RailMe-blanked date, WB-only PDF: whole WB PDF published (trip updates) + notify "
      "owner_direction_absent_blanked (RailMe will show no EB train)",
      decBl["mode"] == "trip_updates" and decBl["scope"]["class"] == "blanked_date"
      and "owner_direction_absent_blanked" in kinds(decBl["findings"], True)
      and sum(1 for r in decBl["_recs"] if r.get("owner_act") == "add") == len(wb_rows()), decBl["findings"])
feed = rt.FeedMessage()
decBl["mode"] = "trip_updates"
B.build_alert(feed, decBl, bargs(), B.posix(DATE, 0))
al = feed.entity[0].alert
check("4k ... its whole-day alert names the direction ('for WESTBOUND trains', direction_id 0 entity)",
      "for WESTBOUND trains" in al.description_text.translation[0].text
      and al.header_text.translation[0].text.endswith("- WESTBOUND")
      and any(ie.HasField("direction_id") and ie.direction_id == 0 for ie in al.informed_entity),
      al.description_text.translation[0].text)
# fully highlighted one-direction table
PEall = mk_parse([("eastbound", EBT, [row("eastbound", t + 3, hl=True) for t in BASE])])
decEa, _ = evaluate(PEall, G_BASE)
check("4l fully highlighted EB-only table: one block without neighbours, every RailMe EB train replaced, WB untouched",
      decEa["mode"] == "trip_updates" and decEa["scope"]["class"] == "whole_table"
      and deleted(decEa["_recs"]) == sorted("E%04d" % t for t in BASE)
      and not any(t.startswith("W") for t in deleted(decEa["_recs"])), deleted(decEa["_recs"])[:5])
PEno = mk_parse([("eastbound", EBT, [row("eastbound", t + 3) for t in BASE])])
decEn, _ = evaluate(PEno, G_BASE)
check("4m EB-only PDF without highlight: whole EB PDF, WB untouched, whole-day alert for EASTBOUND",
      decEn["scope"]["class"] == "no_highlight" and decEn.get("whole_day_direction") == "eastbound"
      and not any(t.startswith("W") for t in deleted(decEn["_recs"])), decEn.get("whole_day_direction"))

# ------------------------------------------------------------------ CLI (main): split pair and same-direction conflict
PYX = [sys.executable, "-I", common.BUILD_FEED]


def cli(name, specs):
    od = os.path.join(OUT, "cli", name)
    shutil.rmtree(od, ignore_errors=True)
    os.makedirs(od)
    args = []
    for k, (url, pj) in enumerate(specs):
        fn = os.path.join(od, "in_%d.parsed.json" % k)
        json.dump(pj, open(fn, "w"), indent=0, sort_keys=True)
        args += ["--item", "%s,%s,%s" % (DATE.isoformat(), url, fn)]
    p = subprocess.run(PYX + ["--gtfs", G_BASE, "--static-version", "synthetic", "--feed-data-folder", "synthetic",
                              "--now", DATE.isoformat() + "T00:30", "--out-dir", od, "--policy", "owner"] + args,
                       capture_output=True, text=True)
    open(os.path.join(od, "build.log"), "w").write(p.stdout + p.stderr)
    d = json.load(open(os.path.join(od, "decisions.json")))["decisions"] if p.returncode == 0 else []
    f = rt.FeedMessage.FromString(open(os.path.join(od, "patco_trip_updates.pb"), "rb").read()) if d else None
    a = rt.FeedMessage.FromString(open(os.path.join(od, "patco_alerts.pb"), "rb").read()) if d else None
    return p.returncode, d, f, a


rc, d, f, a = cli("split_pair", [(ue, PEonly), (uw, PWonly)])
dl = sorted(e.trip_update.trip.trip_id for e in f.entity
            if e.trip_update.trip.schedule_relationship == rt.TripDescriptor.DELETED) if f else None
check("4n CLI: two --item PDFs (EB-only, WB-only) for one date -> one decision, trip updates, 5 WB deletions",
      rc == 0 and len(d) == 1 and d[0]["mode"] == "trip_updates" and dl == EXPECT_DEL and d[0].get("split_pair"),
      (rc, [(x["mode"], x["published"]) for x in d]))
check("4o ... the alert links to the schedules page (two PDFs)",
      a is not None and a.entity[0].alert.url.translation[0].text.endswith("/schedules.asp"))
rc, d, f, a = cli("same_direction", [(ue, PWonly), (uw, PWonly)])
check("4p CLI: two WB-only PDFs for one date -> conflict as before: alert only, whole day, second covered",
      rc == 0 and [x["mode"] for x in d] == ["alert_only", "alert_only"] and d[0].get("conflict")
      and d[1]["published"].startswith("nothing (covered") and len(f.entity) == 0, [(x["mode"], x["published"]) for x in d])
rc, d, f, a = cli("single_two_dir", [("https://www.ridepatco.org/schedules/2026-12-02.pdf", P0)])
check("4q CLI single two-direction PDF unchanged path: trip updates, 5 deletions",
      rc == 0 and d[0]["mode"] == "trip_updates" and sorted(e.trip_update.trip.trip_id for e in f.entity if
                                                            e.trip_update.trip.schedule_relationship ==
                                                            rt.TripDescriptor.DELETED) == EXPECT_DEL)

print("FAILED: %s" % FAIL if FAIL else "ALL OK")
sys.exit(1 if FAIL else 0)
