#!/usr/bin/env python3
"""The owner rule (--policy owner): patco_special_diff.owner_pairing / owner_analysis and the builder's
owner_decision (patco_build_feed).

run:  python -I tests/test_owner_rule.py

Synthetic trips built in code; deterministic. The owner rule, per block of highlighted rows: delete every RailMe
train strictly between the rows printed just before and just after the block, add every block row, leave everything
else as RailMe has it. `literal()` below restates that rule independently and the published schedule is compared
with it. What this proves, by section:
  1  deletions between the neighbouring rows, the block added, non-highlighted rows never published
  2  a neighbour row printed 5 min off RailMe pairs the nearest RailMe train, which is kept
  3  the pairing bound is half the printed gap to the adjacent row (inclusive; ties -> the earlier train); an
     unpaired neighbour is notified and every RailMe train inside the window is deleted
  4  a block at the table start: the window opens at service start
  5  a block at the table end / across midnight
  6  two blocks separated by one row: that row bounds both windows and is paired once
  7  a highlighted row identical to RailMe is left alone; a 1-minute change is still published (publish_tol 0)
  8  short turns are keyed by the median running offset from the table's first station
  9  the class rules (blanked date, no highlight, cell-only marks, whole table)
  10 builder: one alert window per block; whole-day alert rules; window extended over deletions at a table edge
"""
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common  # noqa: E402,F401  (puts patco/ on sys.path)
import patco_special_diff as D  # noqa: E402
import patco_build_feed as B  # noqa: E402

RUN = [0, 2, 3, 6, 8, 10, 12, 16, 18, 22, 24, 26, 27, 28]   # WB running minutes Lindenwold -> 15/16th
FAIL = []
H = lambda h, m: h * 60 + m  # noqa: E731


def trip(direction, t0, row=None, hl=False, partial=False, skip=(), static_id=None, table="T"):
    order = D.ORDER[direction]
    times = {st: t0 + RUN[i] for i, st in enumerate(order) if st not in skip}
    names = [s for s in order if s in times]
    t = {"direction": direction, "times": times, "served": set(times), "first": min(times.values()),
         "last": max(times.values()), "origin": names[0], "dest": names[-1]}
    if static_id is not None:
        t.update(trip_id=static_id, trip_ids=[static_id])
    else:
        t.update(row=row, table=table, highlighted=hl, partial_highlight=partial, skipped=list(skip), missing=[])
    return t


def pdf(rows, direction="westbound", table="T"):
    out = []
    for i, (t0, fl) in enumerate(rows, start=1):
        skip = ()
        if isinstance(fl, tuple):
            fl, skip = fl
        out.append(trip(direction, t0, row=i, hl=fl == "H", partial=fl == "P", skip=skip, table=table))
    return out


def static(t0s, direction="westbound"):
    return [trip(direction, t, static_id="%s%04d" % (direction[0], t)) for t in t0s]


def owner(P, S, publish_tol=0):
    recs = D.classify(P, S, 1, 3)
    sc = D.owner_analysis({"warnings": []}, P, S, recs, publish_tol)
    return recs, sc


def acts(recs):
    """(deleted static first times, added pdf first times, kept) from owner_act."""
    de = sorted(r["static"]["first"] for r in recs if r["owner_act"] in ("del", "del_add"))
    ad = sorted(r["pdf"]["first"] for r in recs if r["owner_act"] in ("add", "del_add"))
    kp = sorted(r["pdf"]["first"] for r in recs if r["owner_act"] == "keep")
    return de, ad, kp


def published(recs, S, direction="westbound"):
    """RailMe static - DELETED + NEW, as (origin, first) pairs, for one direction."""
    gone = {r["static"]["trip_id"] for r in recs if r["owner_act"] in ("del", "del_add")}
    out = [(s["origin"], s["first"]) for s in S if s["direction"] == direction and s["trip_id"] not in gone]
    out += [(r["pdf"]["origin"], r["pdf"]["first"]) for r in recs
            if r["owner_act"] in ("add", "del_add") and r["pdf"]["direction"] == direction]
    return sorted(out)


def literal(P, S, direction="westbound", protect=()):
    """Expected schedule from the owner's rule stated literally (positions only): per block delete every RailMe
    train strictly between the neighbouring rows' keys except those in `protect`, add every block row."""
    off = D.origin_offsets(P + S)
    rows = sorted([p for p in P if p["direction"] == direction], key=lambda p: p["row"])
    keep = [s for s in S if s["direction"] == direction]
    add = []
    i = 0
    while i < len(rows):
        if not D.marked(rows[i]):
            i += 1
            continue
        j = i
        while j + 1 < len(rows) and D.marked(rows[j + 1]):
            j += 1
        L = D.trip_key(rows[i - 1], off) if i > 0 else None
        R = D.trip_key(rows[j + 1], off) if j + 1 < len(rows) else None
        keep = [s for s in keep if s["trip_id"] in protect or not ((L is None or L < D.trip_key(s, off))
                                                                   and (R is None or D.trip_key(s, off) < R))]
        add += rows[i:j + 1]
        i = j + 1
    return sorted([(s["origin"], s["first"]) for s in keep] + [(p["origin"], p["first"]) for p in add])


def check(name, cond, info=""):
    print("%-4s %s %s" % ("ok" if cond else "FAIL", name, info))
    if not cond:
        FAIL.append(name)


W = lambda lst: [("Lindenwold", t) for t in lst]  # noqa: E731
base = [H(9, 0) + 12 * i for i in range(16)]           # 09:00 .. 12:00 every 12 min

# 1. delete between the neighbouring rows, add the block, everything else RailMe
S = static(base)
P = pdf([(H(9, 0), ""), (H(9, 12), ""), (H(9, 40), "H"), (H(10, 0), "H"), (H(10, 20), "H"), (H(10, 48), ""),
         (H(11, 0), "")])
recs, sc = owner(P, S)
b = sc["bands"]["westbound"][0]
de, ad, kp = acts(recs)
check("1a class partial_band, publish owner_blocks", sc["class"] == "partial_band" and sc["publish"] == "owner_blocks")
check("1b window = (09:12, 10:48), both neighbours paired exactly",
      b["window"] == ["09:12", "10:48"] and b["prev"]["kind"] == "exact" and b["next"]["kind"] == "exact", b["window"])
check("1c RailMe 09:24..10:36 deleted, 10:00 identical left alone",
      de == [H(9, 24), H(9, 36), H(9, 48), H(10, 12), H(10, 24), H(10, 36)] and kp == [H(10, 0)], (de, kp))
check("1d NEW = 09:40 and 10:20 only (non-highlighted rows never published)", ad == [H(9, 40), H(10, 20)], ad)
check("1e RailMe 11:12..12:00 (no PDF row, outside the window) kept, reported as info drift",
      sc["static_drift"]["static_trips_without_row"] == 5 and not any(f["notify"] for f in sc["findings"]),
      sc["static_drift"])
check("1f published = literal delete-then-add", published(recs, S) == literal(P, S))

# 2. neighbour row 5 min off RailMe: nearest RailMe train is paired, kept; the printed row is not published
P2 = pdf([(H(9, 0), ""), (H(9, 12), ""), (H(9, 40), "H"), (H(10, 20), "H"), (H(10, 53), ""), (H(11, 12), "")])
recs, sc = owner(P2, S)
nb = sc["neighbours"]
check("2a next row 10:53 paired with RailMe 10:48 (nearest, -5)",
      nb["nearest"] == [{"direction": "westbound", "row": 5, "railme_trip": "w0648", "delta_min": -5}], nb["nearest"])
de, ad, kp = acts(recs)
check("2b RailMe 10:48 kept, window (09:12, 10:53) deletes 09:24..10:36", H(10, 48) not in de
      and de == [H(9, 24), H(9, 36), H(9, 48), H(10, 0), H(10, 12), H(10, 24), H(10, 36)], de)
check("2c 10:53 not published; published = literal with the paired train protected",
      H(10, 53) not in ad and published(recs, S) == literal(P2, S, protect={"w0648"}))
check("2d owner_neighbour_nearest finding, info only",
      [f["kind"] for f in sc["findings"] if f["kind"].startswith("owner")] == ["owner_neighbour_nearest"]
      and not any(f["notify"] for f in sc["findings"]))

# 3. pairing bound: half the printed gap to the adjacent row (inclusive), ties -> earlier
#    rows 09:00 | 09:20 (X) | 09:40 H | 10:00 ; RailMe 09:00, 09:10, 09:35, 10:00
Pq = pdf([(H(9, 0), ""), (H(9, 20), ""), (H(9, 40), "H"), (H(10, 0), "")])
recs, sc = owner(Pq, static([H(9, 0), H(9, 10), H(9, 35), H(10, 0)]))
check("3a X 09:20 pairs RailMe 09:10 (exactly half the 20-min gap to 09:00, inclusive, -10)",
      [(x["row"], x["delta_min"]) for x in sc["neighbours"]["nearest"]] == [(2, -10)], sc["neighbours"])
recs, sc = owner(Pq, static([H(9, 0), H(9, 9), H(9, 35), H(10, 0)]))
# an unpaired neighbour row is raised as a notification (owner_neighbour_unpaired, notify True)
check("3b RailMe 09:09 is past the half gap: X unpaired, finding owner_neighbour_unpaired (notify)",
      sc["neighbours"]["unpaired"] == [{"direction": "westbound", "row": 2}]
      and [f["notify"] for f in sc["findings"] if f["kind"] == "owner_neighbour_unpaired"] == [True], sc["neighbours"])
S3 = static([H(9, 0), H(9, 15), H(9, 25), H(10, 0)])
recs, sc = owner(Pq, S3)
de, ad, kp = acts(recs)
check("3c tie (09:15 and 09:25 both 5 min from X): earlier 09:15 paired; 09:25 inside the window deleted",
      sc["neighbours"]["nearest"][0]["railme_trip"] == "w0555" and de == [H(9, 25)], (sc["neighbours"], de))
# unpaired neighbour: every RailMe train inside the window is deleted, the row is not published
P3d = pdf([(H(9, 0), ""), (H(9, 20), ""), (H(9, 40), "H"), (H(10, 30), "")])
S3d = static([H(9, 0), H(9, 30), H(9, 45), H(10, 0)])
recs, sc = owner(P3d, S3d)
de, ad, kp = acts(recs)
check("3d next row 10:30 has no free RailMe train in [10:05, open end): unpaired; RailMe 09:45 and 10:00 inside the "
      "window deleted; 10:30 not published", sc["neighbours"]["unpaired"] == [{"direction": "westbound", "row": 4}]
      and de == [H(9, 45), H(10, 0)] and ad == [H(9, 40)], (sc["neighbours"], de, ad))
check("3e prev row 09:20 pairs RailMe 09:30 at the upper half-gap bound (inclusive, +10), kept",
      [(x["row"], x["delta_min"]) for x in sc["neighbours"]["nearest"]] == [(2, 10)] and H(9, 30) not in de,
      sc["neighbours"]["nearest"])
check("3f published = literal with the paired train protected", published(recs, S3d) == literal(P3d, S3d, protect={"w0570"}))

# 4. block at the table start: window opens at service start
P4 = pdf([(H(8, 50), "H"), (H(9, 5), "H"), (H(9, 24), ""), (H(9, 36), "")])
recs, sc = owner(P4, S)
de, ad, kp = acts(recs)
check("4a table-start block: window (service start, 09:24); RailMe 09:00 and 09:12 deleted",
      sc["bands"]["westbound"][0]["window"] == ["service start", "09:24"] and de == [H(9, 0), H(9, 12)], de)
check("4b published = literal", published(recs, S) == literal(P4, S))

# 5. midnight: block at the table end (open window) and a block crossing midnight with a row after it
S5 = static([H(21, 0), H(21, 30), H(22, 0), H(23, 30), H(24, 30)])
P5 = pdf([(H(21, 0), ""), (H(21, 30), "H")])
recs, sc = owner(P5, S5)
de, ad, kp = acts(recs)
check("5a table-end block: window to service end, 22:00, 23:30, 24:30 deleted, 21:30 left alone",
      sc["bands"]["westbound"][0]["window"] == ["21:00", "service end"] and de == [H(22, 0), H(23, 30), H(24, 30)]
      and kp == [H(21, 30)], de)
S5b = static([H(23, 0), H(23, 30), H(24, 0), H(24, 30), H(24, 50)])
P5b = pdf([(H(23, 0), ""), (H(23, 40), "H"), (H(24, 20), "H"), (H(24, 50), "")])
recs, sc = owner(P5b, S5b)
de, ad, kp = acts(recs)
blk = sc["_blocks"]["westbound"][0]
check("5b block 23:40 -> 24:20 with neighbours 23:00 / 24:50: 23:30, 24:00, 24:30 deleted, neighbours kept",
      de == [H(23, 30), H(24, 0), H(24, 30)] and ad == [H(23, 40), H(24, 20)], (de, ad))
check("5c alert window = first block departure .. last block arrival (23:40 .. 24:48)",
      (blk["_first"], blk["_last"]) == (H(23, 40), H(24, 20) + 28), (blk["first"], blk["last"]))

# 6. two blocks separated by one non-highlighted row: that row bounds both windows and is paired once
S6 = static([H(9, 0), H(9, 15), H(9, 40), H(9, 55), H(10, 20)])
P6 = pdf([(H(9, 0), ""), (H(9, 20), "H"), (H(9, 40), ""), (H(10, 0), "H"), (H(10, 20), "")])
recs, sc = owner(P6, S6)
de, ad, kp = acts(recs)
check("6a two blocks, middle row 09:40 exact: 09:15 and 09:55 deleted, 09:40 kept",
      len(sc["bands"]["westbound"]) == 2 and de == [H(9, 15), H(9, 55)] and sc["neighbours"]["total"] == 3, de)
P6b = pdf([(H(9, 0), ""), (H(9, 20), "H"), (H(9, 45), ""), (H(10, 0), "H"), (H(10, 20), "")])
recs, sc = owner(P6b, S6)
de, ad, kp = acts(recs)
check("6b middle row printed 09:45: pairs RailMe 09:40 (-5) for both windows, kept; 09:45 not published",
      de == [H(9, 15), H(9, 55)] and H(9, 45) not in ad and sc["neighbours"]["nearest"][0]["delta_min"] == -5, de)

# 7. a highlighted row identical to RailMe: no TripUpdate (left alone); publish_tol 0 publishes a 1-min change
P7 = pdf([(H(9, 0), ""), (H(9, 12), "H"), (H(9, 24), "")])
recs, sc = owner(P7, static(base[:3]))
check("7a identical highlighted row: left_alone 1, nothing deleted or added",
      sc["left_alone"] == 1 and sc["railme_deleted"] == 0 and sc["pdf_added"] == 0, sc)
P7b = pdf([(H(9, 0), ""), (H(9, 13), "H"), (H(9, 24), "")])
recs, sc = owner(P7b, static(base[:3]))
check("7b highlighted row 1 min off (classify 'unchanged' at tol 1): still DELETED + NEW with publish_tol 0",
      sc["railme_deleted"] == 1 and sc["pdf_added"] == 1 and [r["owner_act"] for r in recs if r["pdf"]
                                                               and r["pdf"]["first"] == H(9, 13)] == ["del_add"])

# 8. short-turn projection (median running offset from the table's first station)
skip4 = ("Lindenwold", "Ashland", "Woodcrest", "Haddonfield")
P8 = pdf([(H(9, 0), ""), (H(9, 12), ""), (H(9, 40), "H"), (H(10, 0), ("", skip4)), (H(10, 12), "")])
recs, sc = owner(P8, static([H(9, 0), H(9, 12), H(9, 24), H(10, 0), H(10, 12)]))
nb8 = sc["neighbours"]["nearest"]
check("8a next row is a short turn from Westmont at 10:08: key projected to 10:00, pairs RailMe 10:00 (nearest, 0)",
      [(x["row"], x["railme_trip"], x["delta_min"]) for x in nb8] == [(4, "w0600", 0)]
      and sc["bands"]["westbound"][0]["window"] == ["09:12", "10:00"], (nb8, sc["bands"]["westbound"][0]["window"]))
de, ad, kp = acts(recs)
check("8b RailMe 09:24 deleted, RailMe 10:00 kept (short turn not published)", de == [H(9, 24)] and ad == [H(9, 40)],
      (de, ad))
P8b = pdf([(H(9, 0), ""), (H(9, 12), ""), (H(9, 30), ("H", skip4[:3])), (H(9, 48), "")])
recs, sc = owner(P8b, static([H(9, 0), H(9, 12), H(9, 24), H(9, 36), H(9, 48)]))
de, ad, kp = acts(recs)
check("8c highlighted short turn from Haddonfield (09:36, key 09:30) replaces RailMe 09:24 and 09:36",
      de == [H(9, 24), H(9, 36)] and ad == [H(9, 36)] and published(recs, static([H(9, 0), H(9, 12), H(9, 24), H(9, 36),
                                                                                  H(9, 48)])) ==
      sorted(W([H(9, 0), H(9, 12), H(9, 48)]) + [("Haddonfield", H(9, 36))]), (de, ad))

# 9. class rules
check("9a RailMe blank -> blanked_date, whole PDF",
      owner(pdf([(base[0], ""), (base[1], "H")]), [])[1]["class"] == "blanked_date")
recs, sc = owner(pdf([(t, "") for t in base[:5]]), S)
check("9b no highlight -> no_highlight, whole PDF: every RailMe trip of the day removed, every row added",
      sc["class"] == "no_highlight" and sc["publish"] == "all" and sc["railme_deleted"] + sc["left_alone"] == 16
      and sc["pdf_added"] + sc["left_alone"] == 5, (sc["railme_deleted"], sc["pdf_added"], sc["left_alone"]))
recs, sc = owner(pdf([(H(9, 0), ""), (H(9, 13), "P"), (H(9, 24), "")]), S)
check("9c cell-only marks, no full row -> cell_only_highlight, whole PDF", sc["class"] == "cell_only_highlight"
      and sc["publish"] == "all")
P9d = pdf([(H(9, 0), ""), (H(9, 12), "H"), (H(9, 24), ""), (H(9, 37), "P"), (H(9, 48), "")])
recs, sc = owner(P9d, static(base[:5]))
check("9d a full row present: a cell-marked row is a block row too (two blocks)",
      sc["class"] == "partial_band" and len(sc["bands"]["westbound"]) == 2, sc["bands"]["westbound"])
SE = static([H(9, 0), H(9, 20), H(9, 40)], "eastbound")
PW = pdf([(H(9, 5), "H"), (H(9, 25), "H")])
PE = pdf([(H(9, 0), ""), (H(9, 22), ""), (H(9, 40), "")], "eastbound", table="E")
recs, sc = owner(PW + PE, S + SE)
de, ad, kp = acts(recs)
check("9e WB table fully highlighted + EB table without highlight: whole_table; all 16 WB RailMe deleted, EB untouched "
      "(its +2 row 09:22 not published)", sc["class"] == "whole_table" and len(de) == 16
      and published(recs, S + SE, "eastbound") == sorted((s["origin"], s["first"]) for s in SE)
      and published(recs, S + SE) == sorted((p["origin"], p["first"]) for p in PW),
      (sc["class"], len(de), published(recs, S + SE, "eastbound")))
check("9f fully highlighted table: one block, no neighbours, window service start .. service end",
      sc["bands"]["westbound"][0]["window"] == ["service start", "service end"]
      and sc["bands"]["westbound"][0]["prev"] is None and sc["bands"]["westbound"][0]["next"] is None)

# 10. builder: owner_decision windows and whole-day rule
args = types.SimpleNamespace(publish_tol=0, alerts_only=False)
recs = D.classify(P, S, 1, 3)
dec = B.owner_decision({"reasons": []}, {"warnings": []}, P, S, recs, args, True)
check("10a builder partial: one window per block = (09:40, 10:48 last arrival), mode trip_updates, not whole-day",
      dec["windows"]["westbound"] == [(H(9, 40), H(10, 20) + 28)] and dec["mode"] == "trip_updates"
      and not dec.get("whole_day") and dec["window_source"] == "owner_block", dec["windows"])
P10 = pdf([(H(5, 0), "H"), (H(9, 0), ""), (H(23, 30), "H")])
recs = D.classify(P10, static([H(5, 0), H(9, 0), H(23, 0)]), 1, 3)
dec = B.owner_decision({"reasons": []}, {"warnings": []}, P10, static([H(5, 0), H(9, 0), H(23, 0)]), recs, args, True)
check("10b block windows spanning >= 18 h -> whole-day alert", dec.get("whole_day") is True)
recs = D.classify(pdf([(t, "") for t in base[:5]]), S, 1, 3)
dec = B.owner_decision({"reasons": []}, {"warnings": []}, pdf([(t, "") for t in base[:5]]), S, recs, args, True)
check("10c whole classes -> whole-day alert, window_source whole_day", dec.get("whole_day") is True
      and dec["window_source"] == "whole_day")
dec = B.owner_decision({"reasons": [], "conflict": True}, {"warnings": []}, P, S, D.classify(P, S, 1, 3), args, False)
check("10d tu gate failed (parse/readers): alert_only, whole-day on conflict", dec["mode"] == "alert_only"
      and dec.get("whole_day") is True)

recs = D.classify(P5, S5, 1, 3)
dec = B.owner_decision({"reasons": []}, {"warnings": []}, P5, S5, recs, args, True)
check("10e table-end block (early end of service): window extended over the RailMe trains it deletes (21:30 .. 24:58)",
      dec["windows"]["westbound"] == [(H(21, 30), H(24, 30) + 28)] and not dec.get("whole_day"), dec["windows"])
S10 = static([H(8, 40), H(9, 0), H(9, 12), H(9, 24)])
P10f = pdf([(H(9, 5), "H"), (H(9, 24), "")])
dec = B.owner_decision({"reasons": []}, {"warnings": []}, P10f, S10, D.classify(P10f, S10, 1, 3), args, True)
check("10f table-start block (later start): window starts at the first deleted RailMe train (08:40 .. 09:33)",
      dec["windows"]["westbound"] == [(H(8, 40), H(9, 5) + 28)], dec["windows"])
dec = B.owner_decision({"reasons": []}, {"warnings": []}, P2, S, D.classify(P2, S, 1, 3), args, True)
check("10g interior block: not extended over the deletions next to it (09:40 .. 10:48, RailMe 09:24 deleted)",
      dec["windows"]["westbound"] == [(H(9, 40), H(10, 20) + 28)], dec["windows"])

print("FAILED: %s" % FAIL if FAIL else "ALL OK")
sys.exit(1 if FAIL else 0)
