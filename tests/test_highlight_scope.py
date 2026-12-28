#!/usr/bin/env python3
"""Edge cases of the highlight scope in patco_special_diff.py (scope_bands / assign_scope / explain_outside /
prefer_highlighted_pairs / stale_base_rows).

run:  python -I tests/test_highlight_scope.py

Synthetic westbound trips are built in code (a 28-minute run Lindenwold -> 15/16th & Locust); section 9 also reads
RailMe's static GTFS from fixtures/patco_20251201_faresV2. Deterministic.
What this proves, by section:
  1  a band's scope runs from the row before it to the row after it: RailMe trains with no row inside it are in
     scope (deleted), a train equal to its unhighlighted row is not; trains after the last row are
     service_span_truncation
  2  the scope is capped 30 minutes before the band: a train 36 minutes before it is outside (UNEXPLAINED)
  3  a band at the end of the table (last trains of the night, past midnight) has an open end
  4  two bands with one unhighlighted row between them get disjoint scopes; the separator row's train stays
  5  a row that skips the first station is keyed by the projected first-station time
  6  a highlighted row's RailMe partner is moved to it from a closer unhighlighted row (prefer_highlighted_pairs)
  7  a row highlighted in single cells only is a band
  8  differences outside every band that equal PATCO's own data are explained (railme_static_discrepancy)
  9  stale_base_rows counts rows that belong to an older timetable version only
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common  # noqa: E402  (puts patco/ on sys.path)
import patco_special_diff as D  # noqa: E402

RUN = [0, 2, 3, 6, 8, 10, 12, 16, 18, 22, 24, 26, 27, 28]   # WB running minutes Lindenwold -> 15/16th
FAIL = []


def wb(t0, row=None, hl=False, partial=False, skip=(), static_id=None):
    times = {st: t0 + RUN[i] for i, st in enumerate(D.STATIONS_WB) if st not in skip}
    names = [s for s in D.STATIONS_WB if s in times]
    t = {"direction": "westbound", "times": times, "served": set(times), "first": min(times.values()),
         "last": max(times.values()), "origin": names[0], "dest": names[-1]}
    if static_id is not None:
        t.update(trip_id=static_id, trip_ids=[static_id])
    else:
        t.update(row=row, table="T", highlighted=hl, partial_highlight=partial, skipped=list(skip), missing=[])
    return t


def pdf(rows):
    """rows: list of (t0, flag) where flag in '', 'H' (highlighted), 'P' (cell highlight), or ('H', skip)"""
    out = []
    for i, (t0, fl) in enumerate(rows, start=1):
        skip = ()
        if isinstance(fl, tuple):
            fl, skip = fl
        out.append(wb(t0, row=i, hl=fl == "H", partial=fl == "P", skip=skip))
    return out


def static(t0s):
    return [wb(t, static_id="s%04d" % t) for t in t0s]


def run(P, S, refs=()):
    recs = D.classify(P, S, 1, 3)
    off = D.origin_offsets(P + S)
    bands = D.scope_bands(P, off)
    D.assign_scope(recs, bands, off, 0)
    items = [r for r in recs if not r["in_scope"] and r["publishes"]]
    D.explain_outside(items, P, off, list(refs))
    return recs, bands, items


def rec_of(recs, static_t0=None, pdf_t0=None):
    for r in recs:
        if static_t0 is not None and r["static"] is not None and r["static"]["first"] == static_t0:
            return r
        if pdf_t0 is not None and r["pdf"] is not None and r["pdf"]["first"] == pdf_t0:
            return r
    raise KeyError((static_t0, pdf_t0))


def check(name, cond, info=""):
    print("%-4s %s %s" % ("ok" if cond else "FAIL", name, info))
    if not cond:
        FAIL.append(name)


H = lambda h, m: h * 60 + m  # noqa: E731
base = [H(9, 0) + 12 * i for i in range(16)]           # 09:00 .. 12:00 every 12 min

# 1. deletion just before / just after a band (two-sided gap, within the 30-min cap) -> in scope
S = static(base)
P = pdf([(H(9, 0), ""), (H(9, 12), ""), (H(9, 40), "H"), (H(10, 0), "H"), (H(10, 20), "H"), (H(10, 48), ""),
         (H(11, 0), "")])   # static 09:24, 09:36 .. 10:36 gone; band 09:40-10:20 (20-min headway)
recs, bands, items = run(P, S)
b = bands["westbound"][0]
check("1a band scope = (prev row, next row)", (b["L"], b["R"]) == (H(9, 12), H(10, 48)), (D.fmt_min(b["L"]), D.fmt_min(b["R"])))
check("1b static 09:24 (16 min before band, no row) in scope", rec_of(recs, H(9, 24))["in_scope"])
check("1c static 10:36 (16 min after band) in scope", rec_of(recs, H(10, 36))["in_scope"])
check("1d static 09:12 anchored to its unhighlighted row -> out of scope", not rec_of(recs, H(9, 12))["in_scope"])
check("1e static 11:12..12:00 absent after last row -> service_span_truncation",
      all(r["verdict"] == "service_span_truncation" for r in items if r["static"]["first"] > H(11, 0)) and items,
      [(D.fmt_min(r["static"]["first"]), r["verdict"]) for r in items])

# 2. gap wider than the cap: a deletion 36 min before the band is outside -> UNEXPLAINED (no refs)
S = static([H(8, 0), H(8, 12), H(9, 4), H(9, 40), H(10, 0)])
P = pdf([(H(8, 0), ""), (H(8, 12), ""), (H(9, 40), "H"), (H(10, 0), "")])
recs, bands, items = run(P, S)
check("2a L capped at band-30", bands["westbound"][0]["L"] == H(9, 10), D.fmt_min(bands["westbound"][0]["L"]))
check("2b static 09:04 (36 min before band) outside, UNEXPLAINED",
      not rec_of(recs, H(9, 4))["in_scope"] and rec_of(recs, H(9, 4))["verdict"] == "UNEXPLAINED")

# 3. band at the table end (last train of the night, crossing midnight): uncapped open end
S = static([H(21, 0), H(21, 30), H(22, 0), H(22, 30), H(23, 0), H(23, 30), H(24, 0), H(24, 30)])
P = pdf([(H(21, 0), ""), (H(21, 30), "H")])   # early end of service: last train 21:30, highlighted
recs, bands, items = run(P, S)
check("3a table-end band: R unbounded", bands["westbound"][0]["R"] is None)
check("3b static 22:00..24:30 (up to 3 h after, past midnight) all in scope",
      all(rec_of(recs, t)["in_scope"] for t in (H(22, 0), H(23, 30), H(24, 30))))
check("3c nothing outside", not items)

# 4. bands that touch (one unhighlighted row between them)
S = static([H(9, 0), H(9, 12), H(9, 24), H(9, 36), H(9, 48), H(10, 0), H(10, 12)])
P = pdf([(H(9, 0), ""), (H(9, 15), "H"), (H(9, 36), ""), (H(9, 55), "H"), (H(10, 12), "")])
recs, bands, items = run(P, S)
b1, b2 = bands["westbound"]
check("4a scopes disjoint, separator row excluded", b1["R"] == H(9, 36) and b2["L"] == H(9, 36))
check("4b static 09:24 -> band 1, 09:48 -> band 2",
      rec_of(recs, H(9, 24))["band"] == 0 and rec_of(recs, H(9, 48))["band"] == 1)
check("4c static 09:36 anchored to the separator row", not rec_of(recs, H(9, 36))["in_scope"])

# 5. first station skipped: key projected from the origin
S = static([H(9, 0), H(9, 12), H(9, 24), H(9, 36)])
P = pdf([(H(9, 0), ""), (H(9, 12), ("H", ("Lindenwold",))), (H(9, 36), "")])  # 09:12 skips Lindenwold
recs, bands, items = run(P, S)
r = rec_of(recs, pdf_t0=H(9, 14))     # origin Ashland 09:14
check("5a skipped-first-station row keyed 09:12 (projected)", D.trip_key(r["pdf"], D.origin_offsets(P + S)) == H(9, 12))
check("5b PDF row has no partner (origin differs) -> NEW; static 09:12 and 09:24 deleted in scope",
      r["in_scope"] and r["cls"] == "added" and rec_of(recs, H(9, 12))["in_scope"] and rec_of(recs, H(9, 24))["in_scope"],
      r["cls"])

# 6. static partner of a highlighted row lies on the other side of the previous row's key
S = static([H(9, 0), H(9, 10), H(9, 20)])
P = pdf([(H(9, 0), ""), (H(9, 9), ""), (H(9, 12), "H"), (H(9, 20), "")])  # 09:09 is a new unhighlighted row
recs, bands, items = run(P, S)
r = rec_of(recs, pdf_t0=H(9, 12))
q = rec_of(recs, pdf_t0=H(9, 9))
check("6a global matching pairs static 09:10 with the closer unhighlighted 09:09 (outside, UNEXPLAINED)",
      r["cls"] == "added" and q["static"] is not None and q["verdict"] == "UNEXPLAINED", (r["cls"], q["cls"]))
n = D.prefer_highlighted_pairs(recs)
check("6b mismatch re-pairing: static 09:10 moves to highlighted 09:12 (in scope, retimed); 09:09 left outside",
      n == 1 and r["cls"] == "retimed" and r["static"]["first"] == H(9, 10) and q["cls"] == "added", (n, r["cls"], q["cls"]))

# 7. cell-level highlight marks the row
S = static([H(9, 0), H(9, 12), H(9, 24)])
P = pdf([(H(9, 0), ""), (H(9, 13), "P"), (H(9, 24), "")])
recs, bands, items = run(P, S)
check("7 partial (cell) highlight row is a band", len(bands["westbound"]) == 1 and rec_of(recs, pdf_t0=H(9, 13))["in_scope"])

# 8. outside differences equal to PATCO's own data are explained; a static trip absent from PATCO data too
S = static([H(9, 0), H(9, 12), H(9, 24), H(9, 36), H(22, 0)])
ref = static([H(9, 0), H(9, 12), H(9, 25), H(9, 36)])        # PATCO says 09:25, RailMe 09:24; no 22:00 train
P = pdf([(H(9, 0), ""), (H(9, 12), "H"), (H(9, 25), ""), (H(9, 36), ""), (H(9, 48), "")])
recs, bands, items = run(P, S, refs=[("patco_gtfs_regular", ref)])
v = {(D.fmt_min((r["pdf"] or r["static"])["first"]), r["cls"]): r["verdict"] for r in items}
check("8a 09:25 row equal to PATCO data -> railme_static_discrepancy", v.get(("09:25", "unchanged")) == "railme_static_discrepancy", v)
check("8b 09:48 row not in PATCO data -> UNEXPLAINED", v.get(("09:48", "added")) == "UNEXPLAINED", v)
check("8c static 22:00 after the table end -> service_span_truncation", v.get(("22:00", "removed")) == "service_span_truncation", v)

# 9. stale_base_rows: rows of an older timetable version (and of no current service) are counted; current ones are not
import datetime as _dt  # noqa: E402
G = D.Gtfs(common.GTFS)
d9 = _dt.date(2026, 12, 24)
cur9 = [dict(t, row=i) for i, t in enumerate(D.static_trips(G, D.regular_by_type(G, d9)["weekday"]), 1)]
old9 = [dict(t, row=1000 + i) for i, t in enumerate(D.static_trips(G, {"1"}), 1)]
only_old = [t for r in D.classify(old9, [x for s in D.regular_by_type(G, d9).values() for x in D.static_trips(G, s)], 0, 0)
            if r["cls"] == "added" for t in [r["pdf"]]]
n0 = D.stale_base_rows(cur9, cur9, G, d9)[0]
n1, nm1, _ = D.stale_base_rows(cur9[:100] + only_old[:10], cur9, G, d9)
n2 = D.stale_base_rows(cur9[:100] + only_old[:10], cur9, G, d9, refs=[("timetable_pdf", only_old[:10])])[0]
check("9a current weekday PDF -> 0 stale rows", n0 == 0, n0)
check("9b 10 rows only in old weekday svc 1 -> 10 stale rows from svc 1", n1 == 10 and ":svc 1 (" in (nm1 or ""), (n1, nm1))
check("9c same rows present in a PATCO reference (current) -> not stale", n2 == 0, n2)

print("FAILED: %s" % FAIL if FAIL else "ALL OK")
sys.exit(1 if FAIL else 0)
