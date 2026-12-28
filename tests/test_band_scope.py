#!/usr/bin/env python3
"""The band scope (patco_special_diff.band_analysis) and two builder helpers (patco_build_feed).

run:  python -I tests/test_band_scope.py

Synthetic westbound trips built in code (same shapes as test_highlight_scope.py); deterministic.
What this proves, by section:
  1  a band's window is bounded by the neighbouring unhighlighted rows (no cap): RailMe trains with no row inside it
     are in scope (DELETED); a train equal to its unhighlighted row is not; trains after the last row are drift
  2  no 30-minute edge cap: a train 36 minutes before the band is still in scope
  3  a band at the table end (past midnight) has an open window
  4  the class rules: no highlight / every row highlighted / RailMe without trips -> the whole PDF
  5  colour_agnostic: an old "non-yellow highlight" parser warning no longer decides the class
  6  require_full_row: single-cell marks alone do not make a PDF partial
  7  base_match_min: a partial PDF whose unhighlighted rows do not match RailMe is published whole, with a
     notification; the threshold is strict
  8  an unhighlighted row 2 minutes off RailMe is not published, only reported as drift (info)
  9  builder: parse flags become one notification; notifications fold everything about one PDF into one issue
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common  # noqa: E402,F401  (puts patco/ on sys.path)
import patco_special_diff as D  # noqa: E402
import patco_build_feed as B  # noqa: E402

RUN = [0, 2, 3, 6, 8, 10, 12, 16, 18, 22, 24, 26, 27, 28]   # WB running minutes Lindenwold -> 15/16th
FAIL = []
H = lambda h, m: h * 60 + m  # noqa: E731


def wb(t0, row=None, hl=False, partial=False, skip=(), static_id=None, table="T"):
    times = {st: t0 + RUN[i] for i, st in enumerate(D.STATIONS_WB) if st not in skip}
    names = [s for s in D.STATIONS_WB if s in times]
    t = {"direction": "westbound", "times": times, "served": set(times), "first": min(times.values()),
         "last": max(times.values()), "origin": names[0], "dest": names[-1]}
    if static_id is not None:
        t.update(trip_id=static_id, trip_ids=[static_id])
    else:
        t.update(row=row, table=table, highlighted=hl, partial_highlight=partial, skipped=list(skip), missing=[])
    return t


def pdf(rows):
    out = []
    for i, (t0, fl) in enumerate(rows, start=1):
        skip = ()
        if isinstance(fl, tuple):
            fl, skip = fl
        out.append(wb(t0, row=i, hl=fl == "H", partial=fl == "P", skip=skip))
    return out


def static(t0s):
    return [wb(t, static_id="s%04d" % t) for t in t0s]


def band(P, S, parsed=None, **kw):
    recs = D.classify(P, S, 1, 3)
    sc = D.band_analysis(parsed or {"warnings": []}, P, S, recs, None, "pdf", 0, **kw)
    return recs, sc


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


base = [H(9, 0) + 12 * i for i in range(16)]           # 09:00 .. 12:00 every 12 min

# 1. band window = neighbouring non-highlighted rows (no cap): deletions next to the band are in the window
S = static(base)
P = pdf([(H(9, 0), ""), (H(9, 12), ""), (H(9, 40), "H"), (H(10, 0), "H"), (H(10, 20), "H"), (H(10, 48), ""),
         (H(11, 0), "")])
recs, sc = band(P, S)
w = sc["bands"]["westbound"][0]["window"]
check("1a class partial_band, publish in_band_only", sc["class"] == "partial_band" and sc["publish"] == "in_band_only")
check("1b window = (09:12, 10:48)", w == ["09:12", "10:48"], w)
check("1c static 09:24 / 10:36 (no row, inside window) in scope -> DELETED",
      rec_of(recs, H(9, 24))["in_scope"] and rec_of(recs, H(10, 36))["in_scope"])
check("1d static 09:12 (equal to its unhighlighted row) out of scope", not rec_of(recs, H(9, 12))["in_scope"])
check("1e static 11:12..12:00 after the last row: out of scope (RailMe kept), counted as drift",
      not rec_of(recs, H(11, 12))["in_scope"] and sc["static_drift"]["static_trips_without_row"] == 5,
      sc["static_drift"]["static_trips_without_row"])

# 2. no edge cap: a deletion 36 min before the band is still inside the window (highlight scope capped it at 30)
S = static([H(8, 0), H(8, 12), H(9, 4), H(9, 40), H(10, 0)])
P = pdf([(H(8, 0), ""), (H(8, 12), ""), (H(9, 40), "H"), (H(10, 0), "")])
recs, sc = band(P, S)
check("2a window starts at the previous row 08:12 (no cap)", sc["bands"]["westbound"][0]["window"][0] == "08:12")
check("2b static 09:04 (36 min before band) in scope -> DELETED", rec_of(recs, H(9, 4))["in_scope"])

# 3. band at the table end crosses midnight: open window
S = static([H(21, 0), H(21, 30), H(22, 0), H(23, 30), H(24, 30)])
P = pdf([(H(21, 0), ""), (H(21, 30), "H")])
recs, sc = band(P, S)
check("3 table-end band: window open, 22:00..24:30 in scope",
      sc["bands"]["westbound"][0]["window"][1] == "table end" and all(rec_of(recs, t)["in_scope"] for t in (H(22, 0), H(24, 30))))

# 4. class rules
S = static(base)
check("4a no highlight -> no_highlight, whole PDF", band(pdf([(t, "") for t in base[:5]]), S)[1]["class"] == "no_highlight")
check("4b every row highlighted -> whole_table, whole PDF",
      band(pdf([(t, "H") for t in base[:5]]), S)[1]["publish"] == "all")
check("4c RailMe has no trip -> blanked_date, whole PDF", band(pdf([(base[0], ""), (base[1], "H")]), [])[1]["class"] == "blanked_date")

# 5. colour-agnostic: the old parser's 'non-yellow highlight' warning no longer decides the class
P = pdf([(H(9, 0), ""), (H(9, 12), "H"), (H(9, 24), "")])
old = {"warnings": ["legend names blue: non-yellow highlight, not detected"]}
check("5a without the option: non_yellow_legend (whole PDF)", band(P, static(base), old)[1]["class"] == "non_yellow_legend")
check("5b colour_agnostic: class from the detected highlight -> partial_band",
      band(P, static(base), old, colour_agnostic=True)[1]["class"] == "partial_band")

# 6. require_full_row: cell-only marks do not make a PDF partial
P = pdf([(H(9, 0), ""), (H(9, 13), "P"), (H(9, 24), "")])
check("6a default: a cell-highlighted row is a band (partial_band)", band(P, static(base))[1]["class"] == "partial_band")
r6 = band(P, static(base), require_full_row=True)[1]
check("6b require_full_row: cell-only -> no_highlight, whole PDF", r6["class"] == "no_highlight" and r6["cell_only_highlight"])
P = pdf([(H(9, 0), ""), (H(9, 12), "H"), (H(9, 24), ""), (H(9, 37), "P"), (H(9, 48), "")])
r6c = band(P, static(base[:5]), require_full_row=True)
check("6c one full row present: still partial, and the cell-highlighted row is its own band",
      r6c[1]["class"] == "partial_band" and len(r6c[1]["bands"]["westbound"]) == 2)

# 7. base_match_min: partial PDF whose non-highlighted rows do not match RailMe -> whole PDF + notify
S = static(base)
good = pdf([(t, "H" if i == 5 else "") for i, t in enumerate(base)])
recs, sc = band(good, S, base_match_min=90)
check("7a all non-highlighted rows equal RailMe: 100%, stays partial", sc["class"] == "partial_band"
      and sc["static_drift"]["base_match_pct"] == 100.0, sc["static_drift"].get("base_match_pct"))
bad = pdf([(t + (5 if i % 2 else 0), "H" if i == 5 else "") for i, t in enumerate(base)])  # every other row +5
recs, sc = band(bad, S, base_match_min=90)
check("7b half the non-highlighted rows differ: partial_low_base_match, publish all, notify finding",
      sc["class"] == "partial_low_base_match" and sc["publish"] == "all" and all(r["in_scope"] for r in recs)
      and [f["kind"] for f in sc["findings"]] == ["partial_pdf_low_base_match"] and sc["findings"][0]["notify"],
      (sc["class"], sc["static_drift"].get("base_match_pct")))
edge = pdf([(t + (5 if i in (1, 3) else 0), "H" if i == 15 else "") for i, t in enumerate(base[:16])])  # 2/15 differ
s7c = band(edge, S, base_match_min=86.6)[1]
s7d = band(edge, S, base_match_min=86.7)[1]
check("7c threshold is strict: 13/15 = 86.7% stays partial at 86.6, switches at 86.7",
      s7c["class"] == "partial_band" and s7d["class"] == "partial_low_base_match",
      (s7c["static_drift"]["base_match_pct"], s7c["class"], s7d["class"]))
check("7d base_match off (None): same PDF stays partial, drift is info only (notify False)",
      band(bad, S)[1]["class"] == "partial_band" and not any(f["notify"] for f in band(bad, S)[1]["findings"]))

# 8. drift info: an unhighlighted row +2 min is not published (RailMe kept), reported as railme_static_drift
P = pdf([(H(9, 0), ""), (H(9, 14), ""), (H(9, 24), "H"), (H(9, 36), "")])
recs, sc = band(P, static([H(9, 0), H(9, 12), H(9, 24), H(9, 36)]))
check("8 unhighlighted +2 min row: out of scope, drift 1, info finding (no notify)",
      not rec_of(recs, pdf_t0=H(9, 14))["in_scope"] and sc["static_drift"]["pdf_rows_differ"] == 1
      and sc["findings"][0]["kind"] == "railme_static_drift" and not sc["findings"][0]["notify"])

# 9. builder: parse_flags -> one notify finding; notifications fold everything of one PDF into one issue
flags = [{"kind": "duplicate_row", "notify": True, "direction": "westbound", "printed_rows": [47, 50], "first_cell": "3:00P"},
         {"kind": "row_order", "notify": True, "direction": "westbound", "printed_rows_out_of_order": [48]},
         {"kind": "nonmonotonic_trip", "notify": True, "direction": "eastbound", "row": 4, "printed_row": 4,
          "culprits": [{"station": "Ashland", "printed": "03:08", "profile_time": "02:58"}]},
         {"kind": "content_warnings_moved", "notify": True, "warnings": ["x"]}]
f9 = B.printed_as_given_finding(flags)
check("9a printed_as_given finding: 3 irregularities (meta flag not counted), notify",
      f9["kind"] == "pdf_printed_as_given" and f9["notify"] and "3 irregularities" in f9["summary"], f9["summary"][:90])
fl = [dict(f9, key="pdf_printed_as_given:2025-10-27:X.pdf", service_date="2025-10-27", pdf="X.pdf", url="u"),
      {"kind": "human_check", "severity": "warning", "notify": True, "summary": "parse confidence=review",
       "key": "human_check:2025-10-27:X.pdf", "service_date": "2025-10-27", "pdf": "X.pdf", "url": "u"},
      {"kind": "railme_static_drift", "severity": "info", "notify": False, "summary": "d",
       "key": "railme_static_drift:2025-10-27:X.pdf", "service_date": "2025-10-27", "pdf": "X.pdf", "url": "u"}]
n9 = B.notifications(fl)
check("9b one issue per PDF, info-only drift not in it", len(n9) == 1 and n9[0]["kinds"] == ["human_check", "pdf_printed_as_given"],
      [n["title"] for n in n9])

print("FAILED: %s" % FAIL if FAIL else "ALL OK")
sys.exit(1 if FAIL else 0)
