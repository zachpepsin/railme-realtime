#!/usr/bin/env python3
"""Classify every trip of a parsed PATCO special-schedule PDF against a static GTFS service day.

Usage (CLI):
  python -I patco_special_diff.py PARSED.json GTFS_DIR [--date YYYY-MM-DD] [--official-gtfs DIR]
                                  [--tol 1] [--retime-max 3] [--out OUT.json]
                                  [--scope highlight|whole] [--timetable-parsed TT.json] [--publish-tol 0]

Classes (per direction):
  unchanged : PDF trip matched to a static trip_id, same stations served, |delta| <= tol minutes at every stop
  retimed   : PDF trip paired (order-preserving) with a static trip: same origin+destination terminal,
              max |delta| <= retime_max minutes over common stops, but not "unchanged" (a time differs by
              more than tol, or the served-station pattern differs)
  removed   : static trip with no PDF partner
  added     : PDF trip with no static partner

Library use: patco_build_feed.py imports load_gtfs / static_trips / pdf_trips / classify / change_windows.
Inputs are untrusted data; nothing here executes content from them.
"""
import argparse
import csv
import datetime as dt
import json
import os
import re
import sys

STATIONS_WB = ["Lindenwold", "Ashland", "Woodcrest", "Haddonfield", "Westmont", "Collingswood", "Ferry Avenue",
               "Broadway", "City Hall", "Franklin Square", "8th & Market", "9/10th & Locust", "12/13th & Locust",
               "15/16th & Locust"]
ORDER = {"westbound": STATIONS_WB, "eastbound": list(reversed(STATIONS_WB))}
_KEYS = [("lindenwold", "Lindenwold"), ("ashland", "Ashland"), ("woodcrest", "Woodcrest"),
         ("haddonfield", "Haddonfield"), ("westmont", "Westmont"), ("collingswood", "Collingswood"),
         ("ferry", "Ferry Avenue"), ("broadway", "Broadway"), ("city hall", "City Hall"),
         ("franklin", "Franklin Square"), ("8th", "8th & Market")]


def canon(name):
    n = name.lower().strip()
    for k, c in _KEYS:
        if k in n:
            return c
    m = re.match(r"^(9|12|15)\b|^(9|12|15)[-/]", n)
    if m:
        return {"9": "9/10th & Locust", "12": "12/13th & Locust", "15": "15/16th & Locust"}[m.group(1) or m.group(2)]
    return None


_TIME_RE = re.compile(r"^\s*\d+:\d\d(:\d\d)?\s*$")


def _rd(path):
    with open(path, newline="", encoding="utf-8-sig") as f:
        return [{k.strip(): (v or "").strip() for k, v in r.items()} for r in csv.DictReader(f)]


def hms_to_sec(s):
    h, m, *rest = s.strip().split(":")
    return int(h) * 3600 + int(m) * 60 + (int(rest[0]) if rest else 0)


def fmt_min(m):
    return None if m is None else "%02d:%02d" % (m // 60, m % 60)


def fmt_12h(m):
    """Minutes since service-day midnight -> user's alert style '9:25pm' (24:13 -> '12:13am')."""
    h, mi = (m // 60) % 24, m % 60
    return "%d:%02d%s" % ((h % 12) or 12, mi, "am" if h < 12 else "pm")


# ------------------------------------------------------------------ static GTFS
class Gtfs:
    def __init__(self, gdir, lenient=False):
        """lenient=True (used for PATCO's own GTFS, a cross-check source only): tolerate stations absent from
        stops.txt (AddTransit 2025 feeds have no Franklin Square) and stop_times rows without times."""
        self.dir = gdir
        self.name = os.path.basename(os.path.normpath(gdir))
        self.stops = {r["stop_id"]: r for r in _rd(os.path.join(gdir, "stops.txt"))}
        self.station_of = {sid: canon(r["stop_name"]) for sid, r in self.stops.items()}
        self.stop_of_station = {}
        for sid, st in self.station_of.items():
            if st and st not in self.stop_of_station:
                self.stop_of_station[st] = sid
        self.routes = {r["route_id"]: r for r in _rd(os.path.join(gdir, "routes.txt"))}
        self.agency = _rd(os.path.join(gdir, "agency.txt"))
        self.trips = {r["trip_id"]: r for r in _rd(os.path.join(gdir, "trips.txt"))}
        self.calendar = _rd(os.path.join(gdir, "calendar.txt")) if os.path.exists(os.path.join(gdir, "calendar.txt")) else []
        self.calendar_dates = (_rd(os.path.join(gdir, "calendar_dates.txt"))
                               if os.path.exists(os.path.join(gdir, "calendar_dates.txt")) else [])
        self.st = {}
        for r in _rd(os.path.join(gdir, "stop_times.txt")):
            if lenient:
                arr, dep = r.get("arrival_time", ""), r.get("departure_time", "")
                if not (_TIME_RE.match(arr) or _TIME_RE.match(dep)):
                    continue
                r["arrival_time"] = arr if _TIME_RE.match(arr) else dep
                r["departure_time"] = dep if _TIME_RE.match(dep) else arr
            self.st.setdefault(r["trip_id"], []).append(r)
        if lenient:
            self.st = {k: v for k, v in self.st.items() if len(v) >= 2}
        fi = os.path.join(gdir, "feed_info.txt")
        self.feed_info = _rd(fi)[0] if os.path.exists(fi) else None
        missing = [s for s in STATIONS_WB if s not in self.stop_of_station]
        self.missing_stations = missing
        if missing and not lenient:
            raise ValueError("%s: stations not mapped from stops.txt: %s" % (gdir, missing))

    def active_services(self, date, regular_only=False):
        ymd = date.strftime("%Y%m%d")
        wd = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"][date.weekday()]
        act = set()
        for r in self.calendar:
            if r["start_date"] <= ymd <= r["end_date"] and r.get(wd) == "1":
                act.add(r["service_id"])
        if regular_only:
            # regular = calendar.txt service whose date range spans more than a week (excludes one-day specials)
            out = set()
            for r in self.calendar:
                if r["service_id"] in act:
                    span = (dt.datetime.strptime(r["end_date"], "%Y%m%d") - dt.datetime.strptime(r["start_date"], "%Y%m%d")).days
                    if span > 7:
                        out.add(r["service_id"])
            return out
        for r in self.calendar_dates:
            if r["date"] == ymd:
                (act.add if r["exception_type"] == "1" else act.discard)(r["service_id"])
        return act


def static_trips(g, services):
    """Trips of the given service_ids as dicts; PATCO-official 'X Current Day_Tnn'+'X Next Day_Tnn' are merged."""
    raw = {}
    for tid, t in g.trips.items():
        if t["service_id"] not in services or tid not in g.st:
            continue
        rows = sorted(g.st[tid], key=lambda r: int(r["stop_sequence"]))
        raw[tid] = (t, rows)
    groups = {}
    for tid in raw:
        m = re.match(r"^(.*) (Current|Next) Day(_T\d+)$", tid)
        key = (m.group(1) + m.group(3)) if m else tid
        groups.setdefault(key, []).append((1 if (m and m.group(2) == "Next") else 0, tid))
    out = []
    for key, members in groups.items():
        members.sort()
        stops = []
        for nextday, tid in members:
            t, rows = raw[tid]
            for r in rows:
                arr = hms_to_sec(r["arrival_time"] or r["departure_time"])
                dep = hms_to_sec(r["departure_time"] or r["arrival_time"])
                if nextday:
                    arr += 86400
                    dep += 86400
                stops.append({"seq": int(r["stop_sequence"]), "stop_id": r["stop_id"],
                              "station": g.station_of.get(r["stop_id"]), "arr": arr, "dep": dep,
                              "pickup_type": r.get("pickup_type", ""), "drop_off_type": r.get("drop_off_type", "")})
        t0 = raw[members[0][1]][0]
        names = [s["station"] for s in stops]
        if names and names[0] == ORDER["westbound"][0] or (names and names[-1] == ORDER["westbound"][-1]):
            direction = "westbound"
        else:
            direction = "eastbound"
        times = {s["station"]: s["arr"] // 60 for s in stops}
        out.append({"trip_id": members[0][1] if len(members) == 1 else key,
                    "trip_ids": [tid for _, tid in members], "service_id": t0["service_id"],
                    "route_id": t0["route_id"], "direction": direction, "direction_id": t0.get("direction_id"),
                    "headsign": t0.get("trip_headsign"), "shape_id": t0.get("shape_id"), "stops": stops,
                    "times": times, "served": set(times), "first": min(times.values()), "last": max(times.values()),
                    "origin": names[0], "dest": names[-1]})
    return out


# ------------------------------------------------------------------ parsed PDF
def _hm(s):
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def pdf_trips(parsed, table=None):
    out = []
    for D in parsed["directions"]:
        if table and D["table"] != table:
            continue
        for t in D["trips"]:
            times = {s: _hm(v) for s, v in t["times"].items() if v is not None}
            if not times:
                continue
            names = [s for s in ORDER[D["direction"]] if s in times]
            out.append({"direction": D["direction"], "table": D.get("table"), "row": t["row"], "times": times,
                        "served": set(times),
                        "skipped": list(t.get("skipped", [])), "missing": list(t.get("missing", [])),
                        "highlighted": bool(t.get("highlighted")), "partial_highlight": bool(t.get("partial_highlight")),
                        "first": min(times.values()),
                        "last": max(times.values()), "origin": names[0], "dest": names[-1]})
    return out


# ------------------------------------------------------------------ classification
def _deltas(p, s):
    common = p["served"] & s["served"]
    return {st: p["times"][st] - s["times"][st] for st in common}


def classify(P, S, tol=1, retime_max=3):
    """Return (records, pairs). records: one per PDF trip and per removed static trip."""
    recs = []
    for direction in ("westbound", "eastbound"):
        Pd = sorted([p for p in P if p["direction"] == direction], key=lambda x: (x["first"], x["row"]))
        Sd = sorted([s for s in S if s["direction"] == direction], key=lambda x: (x["first"], x["trip_id"]))
        # 1) unchanged: same served set, |delta| <= tol everywhere; greedy by (max, sum)
        cands = []
        for i, p in enumerate(Pd):
            for j, s in enumerate(Sd):
                if p["served"] != s["served"] or abs(p["first"] - s["first"]) > tol:
                    continue
                d = _deltas(p, s)
                mx = max(abs(v) for v in d.values())
                if mx <= tol:
                    cands.append((mx, sum(abs(v) for v in d.values()), i, j))
        cands.sort()
        up, us = {}, {}
        for mx, sm, i, j in cands:
            if i in up or j in us:
                continue
            up[i], us[j] = j, i
        # 2) retimed: order-preserving DP over the leftovers
        Pl = [i for i in range(len(Pd)) if i not in up]
        Sl = [j for j in range(len(Sd)) if j not in us]
        U = float(retime_max)  # cost of leaving a trip unpaired; pairing cost = max |delta| (<= retime_max)

        def pair_cost(p, s):
            if p["origin"] != s["origin"] or p["dest"] != s["dest"]:
                return None
            d = _deltas(p, s)
            if len(d) < 2:
                return None
            mx = max(abs(v) for v in d.values())
            if mx > retime_max:
                return None
            return mx + (0.5 if p["served"] != s["served"] else 0.0)

        n, m = len(Pl), len(Sl)
        INF = float("inf")
        dp = [[INF] * (m + 1) for _ in range(n + 1)]
        bk = [[None] * (m + 1) for _ in range(n + 1)]
        dp[0][0] = 0.0
        for a in range(n + 1):
            for b in range(m + 1):
                cur = dp[a][b]
                if cur == INF:
                    continue
                if a < n and cur + U < dp[a + 1][b]:
                    dp[a + 1][b], bk[a + 1][b] = cur + U, ("p", a, b)
                if b < m and cur + U < dp[a][b + 1]:
                    dp[a][b + 1], bk[a][b + 1] = cur + U, ("s", a, b)
                if a < n and b < m:
                    c = pair_cost(Pd[Pl[a]], Sd[Sl[b]])
                    if c is not None and cur + c < dp[a + 1][b + 1]:
                        dp[a + 1][b + 1], bk[a + 1][b + 1] = cur + c, ("ps", a, b)
        rp, rs = {}, {}
        a, b = n, m
        while (a, b) != (0, 0):
            kind, pa, pb = bk[a][b]
            if kind == "ps":
                rp[Pl[pa]], rs[Sl[pb]] = Sl[pb], Pl[pa]
            a, b = pa, pb
        for i, p in enumerate(Pd):
            if i in up:
                s = Sd[up[i]]
                d = _deltas(p, s)
                recs.append({"cls": "unchanged", "direction": direction, "pdf": p, "static": s,
                             "max_delta": max(abs(v) for v in d.values()), "deltas": d})
            elif i in rp:
                s = Sd[rp[i]]
                d = _deltas(p, s)
                recs.append({"cls": "retimed", "direction": direction, "pdf": p, "static": s,
                             "max_delta": max(abs(v) for v in d.values()), "deltas": d,
                             "pattern_change": sorted(p["served"] ^ s["served"])})
            else:
                recs.append({"cls": "added", "direction": direction, "pdf": p, "static": None})
        for j, s in enumerate(Sd):
            if j not in us and j not in rs:
                recs.append({"cls": "removed", "direction": direction, "pdf": None, "static": s})
    return recs


def _span(r):
    """(first departure, last arrival) of the changed item, using PDF times when present."""
    t = r["pdf"] or r["static"]
    a, b = t["first"], t["last"]
    if r["pdf"] and r["static"] and r["cls"] == "retimed":
        a, b = min(a, r["static"]["first"]), max(b, r["static"]["last"])
    return a, b


def mark_baseline_issues(recs, official_regular, baseline_regular, tol=1):
    """Flag changes that are really baseline-GTFS errors rather than PATCO special-schedule changes:
    - an added/retimed PDF trip that PATCO's official *regular* service has but the baseline's regular
      service does not (baseline timetable differs from PATCO's), or
    - a removed baseline trip of a regular service that PATCO's official regular service does not have.
    Holiday removals via calendar_dates are not baseline issues (both regular services agree)."""
    if not official_regular:
        return
    def match(t, pool):
        for s in pool or []:
            if s["direction"] == t["direction"] and s["served"] == t["served"]:
                d = _deltas(t, s)
                if d and max(abs(v) for v in d.values()) <= tol:
                    return s["trip_id"]
        return None
    reg_ids = set(s["trip_id"] for s in baseline_regular or [])
    for r in recs:
        if r["cls"] in ("added", "retimed"):
            m = match(r["pdf"], official_regular)
            if m and not match(r["pdf"], baseline_regular):
                r["baseline_issue"] = ("PDF trip equals PATCO official regular trip %s but the baseline's regular "
                                       "service has no such trip" % m)
        elif r["cls"] == "removed" and r["static"]["trip_id"] in reg_ids:
            if not match(r["static"], official_regular):
                r["baseline_issue"] = ("baseline regular trip %s has no equal in PATCO official regular service"
                                       % r["static"]["trip_id"])


def change_windows(recs, merge_gap=60, exclude_baseline_issues=True):
    """Per direction: contiguous runs of changed items (retimed/added/removed) not interrupted by an
    unchanged PDF trip, then merged when the gap between runs is <= merge_gap minutes. Items flagged as
    baseline-GTFS errors are left out (they are corrections, not PATCO special-schedule changes)."""
    out = {}
    for direction in ("westbound", "eastbound"):
        items = sorted([r for r in recs if r["direction"] == direction
                        and not (exclude_baseline_issues and r.get("baseline_issue"))], key=lambda r: _span(r)[0])
        runs, cur = [], []
        for r in items:
            if r["cls"] == "unchanged":
                if cur:
                    runs.append(cur)
                    cur = []
            else:
                cur.append(r)
        if cur:
            runs.append(cur)
        wins = []
        for run in runs:
            a = min(_span(r)[0] for r in run)
            b = max(_span(r)[1] for r in run)
            n = len(run)
            if wins and a - wins[-1][1] <= merge_gap:
                wins[-1] = [wins[-1][0], max(b, wins[-1][1]), wins[-1][2] + n]
            else:
                wins.append([a, b, n])
        out[direction] = [{"start": w[0], "end": w[1], "changed_items": w[2]} for w in wins]
    return out


def highlight_windows(parsed):
    out = {"westbound": [], "eastbound": []}
    for w in parsed.get("highlight_windows", []):
        out[w["direction"]].append({"start": _hm(w["start"]), "end": _hm(w["end"]), "trips": w["trips"]})
    return out


def highlight_check(parsed, recs, official_regular=None, official_date=None, tol=1):
    """Compare the set of changed PDF trips with the set of highlighted PDF trips and explain mismatches."""
    mode = parsed.get("highlight_summary", {}).get("mode")
    hw = highlight_windows(parsed)
    changed = [r for r in recs if r["cls"] in ("retimed", "added")]
    hl_unchanged = [r for r in recs if r["cls"] == "unchanged" and r["pdf"]["highlighted"]]
    ch_not_hl = [r for r in changed if not r["pdf"]["highlighted"]]
    removed = [r for r in recs if r["cls"] == "removed"]
    rem_uncovered = [r for r in removed
                     if not any(w["start"] - 15 <= r["static"]["first"] <= w["end"] for w in hw[r["direction"]])]

    def in_feed(p, trips):
        for s in trips or []:
            if s["direction"] == p["direction"] and s["served"] == p["served"]:
                d = _deltas(p, s)
                if d and max(abs(v) for v in d.values()) <= tol:
                    return s["trip_id"]
        return None

    def explain(r, kind):
        p = r["pdf"]
        if mode == "all":
            return "PATCO highlighted the whole table (legend: 'adjusted departure times'); trip is identical to the regular schedule"
        if mode == "none":
            return "holiday-style PDF: no highlights at all; the whole service day is special"
        if kind == "hl_unchanged":
            return "inside a highlighted band but identical to static: PATCO bands whole time blocks (upper bound)"
        # changed but not highlighted
        reg = in_feed(p, official_regular)
        if reg:
            return ("PDF matches PATCO's official regular service (%s) but not the baseline GTFS: baseline data "
                    "discrepancy, not a special-schedule change" % reg)
        day = in_feed(p, official_date)
        if day:
            return "matches PATCO's official GTFS for this date (%s): change known to PATCO's feed but not highlighted" % day
        return "UNEXPLAINED: changed vs baseline, not highlighted, and not in PATCO's official GTFS (check parse/baseline)"

    res = {"highlight_mode": mode,
           "changed_pdf_trips": len(changed),
           "highlighted_pdf_trips": sum(1 for r in recs if r["pdf"] and r["pdf"]["highlighted"]),
           "sets_equal": not hl_unchanged and not ch_not_hl,
           "highlighted_but_unchanged": [
               {"direction": r["direction"], "row": r["pdf"]["row"], "pdf_first": fmt_min(r["pdf"]["first"]),
                "static_trip_id": r["static"]["trip_id"], "why": explain(r, "hl_unchanged")} for r in hl_unchanged],
           "changed_but_not_highlighted": [
               {"direction": r["direction"], "row": r["pdf"]["row"], "cls": r["cls"],
                "pdf_first": fmt_min(r["pdf"]["first"]),
                "static_trip_id": r["static"]["trip_id"] if r["static"] else None,
                "why": explain(r, "ch_not_hl")} for r in ch_not_hl],
           "removed_outside_highlight_windows": [
               {"direction": r["direction"], "static_trip_id": r["static"]["trip_id"],
                "static_first": fmt_min(r["static"]["first"])} for r in rem_uncovered] if mode == "partial" else None}
    return res


def summarize(parsed, g, date, recs, tol, retime_max, official=None):
    counts = {}
    for r in recs:
        counts[r["cls"]] = counts.get(r["cls"], 0) + 1
    npdf = sum(counts.get(k, 0) for k in ("unchanged", "retimed", "added"))
    nstatic = sum(counts.get(k, 0) for k in ("unchanged", "retimed", "removed"))
    off_reg = off_day = None
    if official is not None:
        off_reg = static_trips(official, official.active_services(date, regular_only=True))
        off_day = static_trips(official, official.active_services(date))
    base_reg = static_trips(g, g.active_services(date, regular_only=True))
    mark_baseline_issues(recs, off_reg, base_reg, tol)
    hc = highlight_check(parsed, recs, off_reg, off_day, tol)
    cw = change_windows(recs)
    per_dir = {}
    for d in ("westbound", "eastbound"):
        c = {}
        for r in recs:
            if r["direction"] == d:
                c[r["cls"]] = c.get(r["cls"], 0) + 1
        per_dir[d] = c

    def rec_out(r):
        o = {"cls": r["cls"], "direction": r["direction"]}
        if r["pdf"]:
            o.update(pdf_row=r["pdf"]["row"], pdf_first=fmt_min(r["pdf"]["first"]), pdf_last=fmt_min(r["pdf"]["last"]),
                     highlighted=r["pdf"]["highlighted"])
        if r["static"]:
            o.update(static_trip_id=r["static"]["trip_id"], static_first=fmt_min(r["static"]["first"]),
                     static_last=fmt_min(r["static"]["last"]))
        if r["cls"] in ("unchanged", "retimed"):
            o["max_delta_min"] = r["max_delta"]
        if r.get("baseline_issue"):
            o["baseline_issue"] = r["baseline_issue"]
        if r["cls"] == "retimed":
            o["deltas"] = {k: v for k, v in r["deltas"].items() if v}
            if r.get("pattern_change"):
                o["pattern_change"] = r["pattern_change"]
        return o

    return {"parsed": parsed["source_file"], "gtfs": g.name, "date": date.isoformat(),
            "services": sorted(g.active_services(date)), "tol_min": tol, "retime_max_min": retime_max,
            "parse_confidence": parsed.get("confidence"),
            "counts": counts, "pdf_trips": npdf, "static_trips": nstatic, "per_direction": per_dir,
            "rates": {"pdf_unchanged": round(counts.get("unchanged", 0) / npdf, 3) if npdf else None,
                      "static_kept": round(counts.get("unchanged", 0) / nstatic, 3) if nstatic else None},
            "change_windows": {d: [{"start": fmt_min(w["start"]), "end": fmt_min(w["end"]),
                                    "changed_items": w["changed_items"]} for w in ws] for d, ws in cw.items()},
            "highlight_windows": {d: [{"start": fmt_min(w["start"]), "end": fmt_min(w["end"]), "trips": w["trips"]}
                                      for w in ws] for d, ws in highlight_windows(parsed).items()},
            "highlight_check": hc,
            "baseline_issues": [rec_out(r) for r in recs if r.get("baseline_issue")],
            "records": [rec_out(r) for r in recs]}


# ------------------------------------------------------------------ highlight scoping (--scope highlight)
# Why: PATCO sometimes starts a special PDF from the wrong base schedule and highlights the (correct) changes, so the
# non-highlighted rows cannot be trusted blindly. "Highlight" scope verifies the non-highlighted part against the
# static schedule; only when that check finds an unexplained difference does it fall back to publishing the bands
# alone ("in-band only"). Every rule below is deterministic (no learned model, no randomness, ties broken by key).
EDGE_CAP_MIN = 30            # a band's scope reaches at most this far past its first/last highlighted departure
#                              towards the neighbouring non-highlighted row (corpus: band-edge deletions sit 4-19 min
#                              from the band; open-ended table ends are not capped: early end of service on 08/09)
PAIR_EXPLAIN_MIN = 10        # a missing static trip next to an explained PDF row (same origin/dest) is the same train
OFFICIAL_CONFIRM = 0.90      # PDF agreement with a dedicated PATCO-GTFS service for the date that counts as confirmed
DOMINANCE_MIN_SHARE = 0.5    # swap: another regular day type explains >= half the PDF rows ...
DOMINANCE_MARGIN = 0.2       # ... and >= 20% of the rows more than the date's own day type does
SCATTER_MAX_ITEMS = 2        # swap: a change window with <= 2 changed items is an isolated difference ...
SCATTER_MIN_RUNS = 3         # ... and >= 3 of them mean the differences are scattered, not windows
WHOLE_SWAP_SHARE = 0.10      # --scope whole, partial PDF: unexplained outside share that counts as a wholesale swap
STALE_MIN_ROWS = 8           # swap: >= 8 PDF rows equal an OLDER regular service and no current one (corpus: real
#                              PDFs max 5 [2026-03-20, partial, in-band], every real whole-class PDF 0; W3 synthetic 14)
# Saturday service on a Sunday is deliberate PATCO practice (PATCO GTFS v24 'Sunday B' 12/20 = regular Saturday on
# 114/118 trips; Flower Show Sunday 2026-03-01 and TW_2026-12-27 both run the Saturday timetable).
SUBSTITUTION_OK = {("sunday", "saturday")}
HOLIDAY_SUBSTITUTES = {"saturday", "sunday"}   # a holiday PDF may run a weekend timetable
DAYTYPES = ["weekday"] * 5 + ["saturday", "sunday"]
_WEEKDAY_KEYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def day_type(date):
    return DAYTYPES[date.weekday()]


def origin_offsets(trips):
    """(direction, station) -> median minutes from the table's first station (trips that serve both)."""
    vals = {}
    for t in trips:
        f = ORDER[t["direction"]][0]
        if f not in t["times"]:
            continue
        for st, v in t["times"].items():
            vals.setdefault((t["direction"], st), []).append(v - t["times"][f])
    return {k: sorted(v)[len(v) // 2] for k, v in sorted(vals.items())}


def marked(p):
    """A PDF row PATCO marked: highlighted, or with at least one highlighted cell (cell-level highlight)."""
    return p["highlighted"] or p.get("partial_highlight", False)


def trip_key(t, off):
    """Departure from the table's first station; for a trip that does not serve it (short turn, skipped first
    station) the origin time projected back by the median running time."""
    o = t["origin"]
    return t["times"][o] - off.get((t["direction"], o), 0)


def scope_bands(P, off, cap=EDGE_CAP_MIN, mk=None):
    """Bands = maximal runs of consecutive marked rows of one table (table order). Scope of a band = the open
    key interval (L, R) between the nearest non-highlighted rows before/after it, each side capped at `cap` minutes
    (default EDGE_CAP_MIN; None = no cap: up to the neighbouring row however far) past the band; a side with no
    neighbouring row (band at the table start/end) is unbounded. mk: row predicate (default marked())."""
    mk = mk or marked
    groups = {}
    for p in P:
        groups.setdefault((p["direction"], p.get("table") or ""), []).append(p)
    bands = {"westbound": [], "eastbound": []}
    for (d, table) in sorted(groups):
        rows = sorted(groups[(d, table)], key=lambda p: p["row"])
        keys = [trip_key(p, off) for p in rows]
        i = 0
        while i < len(rows):
            if not mk(rows[i]):
                i += 1
                continue
            j = i
            while j + 1 < len(rows) and mk(rows[j + 1]):
                j += 1
            lo, hi = keys[i], keys[j]
            pk = keys[i - 1] if i > 0 else None
            nk = keys[j + 1] if j + 1 < len(rows) else None
            bands[d].append({"direction": d, "table": table, "rows": [rows[i]["row"], rows[j]["row"]],
                             "n_rows": j - i + 1, "lo": lo, "hi": hi, "prev_key": pk, "next_key": nk,
                             "L": None if pk is None else (pk if cap is None else max(pk, lo - cap)),
                             "R": None if nk is None else (nk if cap is None else min(nk, hi + cap)),
                             "table_start": i == 0, "table_end": j == len(rows) - 1})
            i = j + 1
    return bands


def in_scope_key(k, b):
    return (b["L"] is None or b["L"] < k) and (b["R"] is None or k < b["R"])


def assign_scope(recs, bands, off, publish_tol=0, mk=None):
    """In scope: a record whose PDF row is marked (highlighted row or cell; its static partner follows it), or a static trip with no PDF
    partner whose key lies inside a band's scope. Static trips matched to a non-highlighted row are out of scope.
    mk: row predicate (default marked())."""
    mk = mk or marked
    bidx = {}
    for d, bl in bands.items():
        for i, b in enumerate(bl):
            for row in range(b["rows"][0], b["rows"][1] + 1):
                bidx[(d, b["table"], row)] = i
    for r in recs:
        if r["pdf"] is not None:
            p = r["pdf"]
            i = bidx.get((r["direction"], p.get("table") or "", p["row"])) if mk(p) else None
        else:
            k = trip_key(r["static"], off)
            hits = [i for i, b in enumerate(bands[r["direction"]]) if in_scope_key(k, b)]
            i = hits[0] if hits else None
        r["band"] = i
        r["in_scope"] = i is not None
        r["publishes"] = r["cls"] != "unchanged" or r["max_delta"] > publish_tol


def _equal_in(t, pool):
    for s in pool:
        if s["direction"] == t["direction"] and s["served"] == t["served"] and \
                all(t["times"][x] == s["times"][x] for x in t["served"]):
            return s
    return None


def _near_equal_in(t, pool):
    """Same direction, served sets differ by at most one station, identical times at every common station."""
    for s in pool:
        if s["direction"] != t["direction"]:
            continue
        C = t["served"] & s["served"]
        if len(C) >= 2 and len(t["served"] ^ s["served"]) <= 1 and all(t["times"][x] == s["times"][x] for x in C):
            return s
    return None


def explain_outside(items, P, off, refs):
    """Deterministic verdict for every out-of-scope difference (refs: [(name, trips)] = PATCO's own regular data
    for the date: official GTFS regular service, timetable PDF table). Order of rules matters and is fixed."""
    span = {}
    for p in P:
        k = trip_key(p, off)
        lo, hi = span.get(p["direction"], (k, k))
        span[p["direction"]] = (min(lo, k), max(hi, k))
    have_refs = any(pool for _, pool in refs)
    explained_pdf = []
    for r in items:
        if r["pdf"] is None:
            continue
        hit = next((nm for nm, pool in refs if pool and _equal_in(r["pdf"], pool)), None) or \
            next((nm + "(one-station)" for nm, pool in refs if pool and _near_equal_in(r["pdf"], pool)), None)
        r["verdict"] = "railme_static_discrepancy" if hit else "UNEXPLAINED"
        r["explained_by"] = hit
        if hit:
            explained_pdf.append(r["pdf"])
    for r in items:
        if r["pdf"] is not None:
            continue
        s = r["static"]
        k = trip_key(s, off)
        lo, hi = span.get(s["direction"], (None, None))
        if lo is not None and (k < lo or k > hi):
            r["verdict"], r["explained_by"] = "service_span_truncation", "before the PDF's first/after its last train"
        elif have_refs and not any(pool and (_equal_in(s, pool) or _near_equal_in(s, pool)) for _, pool in refs):
            r["verdict"], r["explained_by"] = "railme_only_trip", "absent from PDF and from PATCO's own regular data"
        elif any(q["direction"] == s["direction"] and q["origin"] == s["origin"] and q["dest"] == s["dest"]
                 and abs(q["first"] - s["first"]) <= PAIR_EXPLAIN_MIN for q in explained_pdf):
            r["verdict"], r["explained_by"] = "railme_static_discrepancy", "paired with a PDF row equal to PATCO data"
        else:
            r["verdict"], r["explained_by"] = "UNEXPLAINED", None


def prefer_highlighted_pairs(recs, tol=1, retime_max=3):
    """pdf_base_mismatch only: the global matching may pair a static trip with an UNEXPLAINED unhighlighted row
    although a highlighted row without a partner is an equally valid partner (same origin/dest, <= retime_max).
    The highlighted row is the trusted one, so the static trip moves to it: otherwise in-band-only publishing would
    keep the static trip and add the highlighted one (near-duplicate trains). Returns the number of re-pairings."""
    n = 0
    for rq in sorted([r for r in recs if r["pdf"] is not None and r["static"] is not None and not r["in_scope"]
                      and r.get("verdict") == "UNEXPLAINED"], key=lambda r: (r["direction"], r["static"]["first"])):
        s = rq["static"]
        best = None
        for rp in recs:
            if rp["cls"] != "added" or not rp["in_scope"] or rp["direction"] != s["direction"]:
                continue
            p = rp["pdf"]
            if p["origin"] != s["origin"] or p["dest"] != s["dest"]:
                continue
            d = _deltas(p, s)
            mx = max(abs(v) for v in d.values()) if len(d) >= 2 else None
            if mx is None or mx > retime_max:
                continue
            k = (mx, p["first"], p["row"])
            if best is None or k < best[0]:
                best = (k, rp, d, mx)
        if best is None:
            continue
        _, rp, d, mx = best
        same = rp["pdf"]["served"] == s["served"] and mx <= tol
        rp.update(cls="unchanged" if same else "retimed", static=s, deltas=d, max_delta=mx,
                  pattern_change=sorted(rp["pdf"]["served"] ^ s["served"]), repaired_from_row=rq["pdf"]["row"])
        rp["publishes"] = rp["cls"] != "unchanged" or mx > 0
        rq.update(cls="added", static=None, deltas=None, max_delta=None, publishes=True,
                  explained_by="static partner moved to highlighted row %d" % rp["pdf"]["row"])
        n += 1
    return n


def regular_by_type(g, date):
    """Regular (calendar range > 7 days) services whose range covers `date`, grouped by day type."""
    ymd = date.strftime("%Y%m%d")
    out = {}
    for r in g.calendar:
        span = (dt.datetime.strptime(r["end_date"], "%Y%m%d") - dt.datetime.strptime(r["start_date"], "%Y%m%d")).days
        if span <= 7 or not (r["start_date"] <= ymd <= r["end_date"]):
            continue
        days = [k for k in _WEEKDAY_KEYS if r.get(k) == "1"]
        t = "weekday" if days == _WEEKDAY_KEYS[:5] else (days[0] if len(days) == 1 else "+".join(days))
        out.setdefault(t, set()).add(r["service_id"])
    return out


def exact_matches(Q, K):
    """Number of one-to-one exact matches (same served set, identical times)."""
    return sum(1 for r in classify(Q, K, 0, 0) if r["cls"] == "unchanged")


def rank_bases(Q, cands, region, top=3):
    """Score candidate services on a region: matched / max(|Q|, |K in region|). cands: [(name, daytype, trips)]."""
    res = []
    for name, dtp, trips in cands:
        K = [k for k in trips if region(k)]
        if not Q and not K:
            continue
        m = exact_matches(Q, K)
        res.append({"candidate": name, "daytype": dtp, "matched": m, "pdf_rows": len(Q), "candidate_trips": len(K),
                    "match_pct": round(100.0 * m / max(len(Q), len(K)), 1)})
    res.sort(key=lambda x: (-x["match_pct"], -x["matched"], x["candidate"]))
    return res[:top], res


def _regular_rows(g, date, max_age_days=365):
    """Regular calendar rows (range > 7 days) that ended at most max_age_days before `date` (or later)."""
    lim = (date - dt.timedelta(days=max_age_days)).strftime("%Y%m%d")
    out = []
    for r in g.calendar:
        span = (dt.datetime.strptime(r["end_date"], "%Y%m%d") - dt.datetime.strptime(r["start_date"], "%Y%m%d")).days
        if span <= 7 or r["end_date"] < lim:
            continue
        days = [k for k in _WEEKDAY_KEYS if r.get(k) == "1"]
        t = "weekday" if days == _WEEKDAY_KEYS[:5] else (days[0] if len(days) == 1 else "+".join(days))
        out.append((t, r))
    return sorted(out, key=lambda x: (x[1]["service_id"], x[1]["start_date"]))


def base_candidates(g, date, official=None, timetable=None, extra=()):
    """Alternative bases for the finding: every regular service of the static folder (older timetable versions
    included) and of PATCO's GTFS that ended within two years of the date (its feeds are cumulative since 2015),
    the timetable PDF tables, and recent special PDFs (extra: [(name, trips)], e.g. the previous days' PDFs: catches
    a copied-forward base)."""
    out = []
    for src, gg, age in (("static", g, 100000), ("patco_gtfs", official, 730)):
        if gg is None:
            continue
        for t, r in _regular_rows(gg, date, age):
            out.append(("%s:%s:svc %s (%s..%s)" % (src, gg.name, r["service_id"], r["start_date"], r["end_date"]), t,
                        static_trips(gg, {r["service_id"]})))
    for t, trips in sorted((timetable or {}).items()):
        out.append(("timetable_pdf:%s" % t, t, trips))
    for name, trips in extra:
        for p in trips:
            p.setdefault("trip_id", "pdf:%s:%s:%03d" % (name, p["direction"][0].upper(), p["row"]))
        out.append(("special_pdf:%s" % name, "special", trips))
    return out


def timetable_tables(parsed_tt, date):
    """Regular timetable PDF (patco_pdf_parse output of PATCO_Timetable_*.pdf) -> {daytype: trips} if in effect."""
    if not parsed_tt:
        return {}
    eff = parsed_tt.get("effective_date")
    if eff and date < dt.date.fromisoformat(eff):
        return {}
    out = {}
    for D_ in parsed_tt.get("directions", []):
        tl = (D_.get("table") or "").upper()
        t = "saturday" if "SATURDAY" in tl else "sunday" if "SUNDAY" in tl else "weekday" if "MONDAY" in tl else None
        if t and t not in out:
            out[t] = pdf_trips(parsed_tt, D_["table"])
            for p in out[t]:
                p["trip_id"] = "timetable:%s:%s:%03d" % (t, p["direction"][0].upper(), p["row"])
    return out


def official_check(P, official, date, tol=1, retime_max=3):
    if official is None:
        return None
    day = official.active_services(date)
    reg = official.active_services(date, regular_only=True)
    dedicated = sorted(day - reg)
    OS = static_trips(official, day)
    agree = sum(1 for r in classify(P, OS, tol, retime_max) if r["cls"] == "unchanged")
    return {"services": sorted(day), "dedicated": dedicated, "unchanged": agree, "pdf_trips": len(P),
            "rate": round(agree / len(P), 3) if P else None,
            "confirmed": bool(dedicated) and P and agree / len(P) >= OFFICIAL_CONFIRM,
            "conflict": bool(dedicated) and bool(P) and agree / len(P) < OFFICIAL_CONFIRM}


def stale_base_rows(P, S, g, date, official=None, refs=()):
    """PDF rows that differ from the expected static base, equal no CURRENT regular trip (any day type, RailMe static,
    PATCO GTFS regular, timetable PDF), but equal trips of an OLDER regular service (ended before the date; RailMe
    static history, PATCO GTFS ended within 730 days). Returns (best count, candidate name, day type)."""
    Q = [r["pdf"] for r in classify(P, S, 0, 0) if r["pdf"] is not None and r["cls"] != "unchanged"]
    if not Q:
        return 0, None, None
    cur = [t for svcs in regular_by_type(g, date).values() for t in static_trips(g, svcs)]
    for _, pool in refs:
        cur += list(pool or [])
    rest = [r["pdf"] for r in classify(Q, cur, 0, 0) if r["cls"] == "added"]
    if not rest:
        return 0, None, None
    ymd = date.strftime("%Y%m%d")
    best = (0, None, None)
    for src, gg, age in (("static", g, 100000), ("patco_gtfs", official, 730)):
        if gg is None:
            continue
        for t, row in _regular_rows(gg, date, age):
            if row["end_date"] >= ymd:
                continue
            m = exact_matches(rest, static_trips(gg, {row["service_id"]}))
            name = "%s:%s:svc %s (%s..%s)" % (src, gg.name, row["service_id"], row["start_date"], row["end_date"])
            if m > best[0] or (m == best[0] and m and name < best[1]):
                best = (m, name, t)
    return best


def swap_check(P, S, g, date, offc, holiday=False, refs=(), scopable=False, official=None):
    """Wholesale base swap detector for PDFs that cannot be scoped (whole-table highlight, no highlight, non-yellow
    legend, or --scope whole). Fires (-> alert only + notify) on positive evidence only:
      official_conflict   PATCO GTFS has a dedicated service for the date and the PDF disagrees with it (< 90%)
      day_type_dominance  another regular day type explains >= 50% of the rows and >= 20% more rows than the date's
                          own day type (not for Saturday-on-Sunday, nor weekend timetables on a holiday)
      scattered_changes   >= 3 isolated change windows (<= 2 changed items each, windows merged within 60 min);
                          RailMe-only data errors (PDF row equal to PATCO's own regular data, or a static trip
                          absent from it) are left out; not used for partial-band PDFs (--scope whole), where the
                          outside-band check plays this role and legitimate one-row bands are common
      stale_base          >= 8 PDF rows equal an older timetable version and no current regular service (the
                          'wrong base imported' failure on a PDF without usable highlight)
    A dedicated PATCO-GTFS service that agrees (>= 90%) confirms the PDF and suppresses the other two rules."""
    X = day_type(date)
    m = {}
    for t, svcs in sorted(regular_by_type(g, date).items()):
        m[t] = exact_matches(P, static_trips(g, svcs))
    n = len(P)
    others = sorted(((v, t) for t, v in m.items() if t != X), reverse=True)
    mx = m.get(X, 0)
    Y, my = (others[0][1], others[0][0]) if others else (None, 0)
    recs0 = classify(P, S, 0, 3)
    for r in recs0:
        if r["cls"] == "unchanged":
            continue
        if r["pdf"] is not None:
            ok = any(pool and (_equal_in(r["pdf"], pool) or _near_equal_in(r["pdf"], pool)) for _, pool in refs)
        else:
            ok = any(pool for _, pool in refs) and not any(
                pool and (_equal_in(r["static"], pool) or _near_equal_in(r["static"], pool)) for _, pool in refs)
        if ok:
            r["baseline_issue"] = "RailMe-only data difference (PATCO's own regular data agrees with the PDF)"
    cw = change_windows(recs0, exclude_baseline_issues=True)
    tiny = sorted((d, w["start"]) for d, ws in cw.items() for w in ws if w["changed_items"] <= SCATTER_MAX_ITEMS)
    st_n, st_name, st_type = stale_base_rows(P, S, g, date, official, refs)
    rules = {
        "official_confirmed": bool(offc and offc["confirmed"]),
        "official_conflict": bool(offc and offc["conflict"]),
        "day_type_dominance": bool(Y and n and my >= DOMINANCE_MIN_SHARE * n and my - mx >= DOMINANCE_MARGIN * n
                                   and (X, Y) not in SUBSTITUTION_OK and not (holiday and Y in HOLIDAY_SUBSTITUTES)),
        "scattered_changes": not scopable and len(tiny) >= SCATTER_MIN_RUNS,
        "stale_base": st_n >= STALE_MIN_ROWS,
    }
    fired = []
    if rules["official_conflict"]:
        fired.append("official_conflict")
    if not rules["official_confirmed"]:
        fired += [k for k in ("day_type_dominance", "scattered_changes", "stale_base") if rules[k]]
    substitution = bool(Y and n and my >= DOMINANCE_MIN_SHARE * n and my - mx >= DOMINANCE_MARGIN * n)
    return {"expected_daytype": X, "exact_rows_by_daytype": m, "best_other_daytype": Y,
            "day_type_substitution": substitution and not rules["day_type_dominance"],
            "isolated_change_windows": [(d, fmt_min(s)) for d, s in tiny],
            "stale_base_rows": {"rows": st_n, "candidate": st_name, "daytype": st_type}, "rules": rules, "fired": fired,
            "swap": bool(fired)}


def scope_analysis(parsed, P, S, recs, g, date, official=None, timetable=None, scope="highlight", publish_tol=0,
                   holiday=False, reference_pdfs=()):
    """Decide what to publish. Returns a dict; also sets r['in_scope'], r['band'], r['publishes'], r['verdict'].
    publish: 'all'           every difference (PDF wins everywhere)
             'in_band_only'  only in-scope differences (PDF wins inside bands, static outside)
             'none'          swap detected: alert only"""
    mode = parsed.get("highlight_summary", {}).get("mode")
    non_yellow = [w for w in parsed.get("warnings", []) if "non-yellow highlight" in w]
    off = origin_offsets(P + S)
    bands = scope_bands(P, off)
    assign_scope(recs, bands, off, publish_tol)
    tt = timetable or {}
    X = day_type(date)
    refs = []
    if official is not None:
        refs.append(("patco_gtfs_regular", static_trips(official, official.active_services(date, regular_only=True))))
    refs.append(("timetable_pdf", tt.get(X, [])))
    scopable = mode == "partial" and not non_yellow
    items = [r for r in recs if not r["in_scope"] and r["publishes"]] if scopable else []
    explain_outside(items, P, off, refs)
    offc = official_check(P, official, date)
    res = {"scope": scope, "highlight_mode": mode, "non_yellow_legend": non_yellow[:1],
           "bands": {d: [{"rows": b["rows"], "n_rows": b["n_rows"], "first": fmt_min(b["lo"]), "last": fmt_min(b["hi"]),
                          "scope": [fmt_min(b["L"]) if b["L"] is not None else "table start",
                                    fmt_min(b["R"]) if b["R"] is not None else "table end"]}
                         for b in bl] for d, bl in bands.items()},
           "official": offc}
    res["class"] = "partial_band" if scopable else ("non_yellow_legend" if non_yellow else
                                                    {"all": "whole_table", "none": "no_highlight"}.get(mode, str(mode)))
    vc = {}
    for r in items:
        vc[r["verdict"]] = vc.get(r["verdict"], 0) + 1
    unexpl = [r for r in items if r["verdict"] == "UNEXPLAINED"]
    inb = [r for r in recs if r["in_scope"] and r["publishes"]]
    res["whole_pdf_changes"] = sum(1 for r in recs if r["publishes"])
    outside_rows = sum(1 for p in P if not marked(p)) + sum(1 for r in recs if r["cls"] == "removed"
                                                                   and not r["in_scope"])
    res["in_band_changes"] = len(inb) if scopable else None
    res["out_of_band_diffs"] = len(items) if scopable else None
    res["out_of_band_verdicts"] = dict(sorted(vc.items())) if scopable else None
    res["out_of_band_unexplained"] = len(unexpl) if scopable else None
    res["out_of_band_rows"] = outside_rows if scopable else None

    def label(r):
        t = r["pdf"] or r["static"]
        o = {"cls": r["cls"], "direction": r["direction"], "first": fmt_min(t["first"]), "verdict": r["verdict"]}
        if r["pdf"] is not None:
            o["pdf_row"] = r["pdf"]["row"]
        if r["static"] is not None:
            o["static_trip_id"] = r["static"]["trip_id"]
            o["static_first"] = fmt_min(r["static"]["first"])
        if r.get("explained_by"):
            o["explained_by"] = r["explained_by"]
        return o
    res["out_of_band_items"] = [label(r) for r in sorted(items, key=lambda r: (r["direction"], (r["pdf"] or r["static"])["first"],
                                                                                   r["cls"]))]
    findings = []
    if scopable and scope == "highlight":
        res["base_check"] = "verified" if not unexpl else "pdf_base_mismatch"
        res["publish"] = "all" if not unexpl else "in_band_only"
        res["swap"] = None
        if unexpl:
            res["repaired_pairs"] = prefer_highlighted_pairs(recs)
            inb = [r for r in recs if r["in_scope"] and r["publishes"]]
            res["in_band_changes"] = len(inb)
    else:
        res["base_check"] = "not_possible" if not scopable else ("verified" if not unexpl else "pdf_base_mismatch")
        sw = swap_check(P, S, g, date, offc, holiday, refs, scopable, official)
        if scopable and len(unexpl) >= max(1, WHOLE_SWAP_SHARE * outside_rows):
            sw["fired"].append("outside_band_mismatch")
            sw["swap"] = True
        res["swap"] = sw
        res["publish"] = "none" if sw["swap"] else "all"
    if res["base_check"] == "pdf_base_mismatch" or (res["swap"] and res["swap"]["swap"]):
        Q = [p for p in P if not marked(p)] if scopable else list(P)
        allb = [b for bl in bands.values() for b in bl] if scopable else []
        span = {}
        for p in P:
            k = trip_key(p, off)
            lo, hi = span.get(p["direction"], (k, k))
            span[p["direction"]] = (min(lo, k), max(hi, k))

        def region(k):
            kk = trip_key(k, off)
            return k["direction"] in span and span[k["direction"]][0] <= kk <= span[k["direction"]][1] and \
                not any(b["direction"] == k["direction"] and in_scope_key(kk, b) for b in allb)
        topk, allr = rank_bases(Q, base_candidates(g, date, official, tt, reference_pdfs), region)
        exp_svcs = set(regular_by_type(g, date).get(X, ()))
        exp = next((x for x in allr if x["candidate"].startswith("static:") and
                    any(":svc %s (" % sv in x["candidate"] for sv in exp_svcs)), None)
        res["alternative_bases"] = {"top": topk, "expected": exp}
    if res["base_check"] == "pdf_base_mismatch":
        findings.append({"kind": "pdf_base_mismatch", "severity": "warning", "notify": True,
                         "summary": "%d of %d non-highlighted/outside-band items differ from the static schedule "
                                    "without a deterministic explanation" % (len(unexpl), outside_rows),
                         "counts": res["out_of_band_verdicts"],
                         "samples": [label(r) for r in sorted(unexpl, key=lambda r: (r["direction"], (r["pdf"] or r["static"])["first"]))[:5]],
                         "alternative_bases": res.get("alternative_bases"),
                         "action": ("published the in-band changes only (%d); outside-band rows ignored, static "
                                    "schedule kept there" % len(inb)) if scope == "highlight" else
                                   ("--scope whole: TripUpdates withheld (wholesale_base_swap)" if res["swap"]["swap"]
                                    else "--scope whole: entire PDF published (user-accepted risk)")})
    elif items and scopable:
        findings.append({"kind": "outside_band_differences_explained", "severity": "info", "notify": False,
                         "summary": "%d outside-band differences, all explained (%s); published like the rest of "
                                    "the PDF" % (len(items), ", ".join("%s=%d" % kv for kv in sorted(vc.items()))),
                         "counts": res["out_of_band_verdicts"], "items": res["out_of_band_items"][:10]})
    if res["swap"] and res["swap"]["swap"]:
        findings.append({"kind": "wholesale_base_swap", "severity": "warning", "notify": True,
                         "summary": "wholesale base swap suspected (%s): TripUpdates withheld, alert only"
                                    % ", ".join(res["swap"]["fired"]),
                         "detector": {k: res["swap"][k] for k in ("expected_daytype", "exact_rows_by_daytype",
                                                                  "best_other_daytype", "isolated_change_windows",
                                                                  "stale_base_rows")},
                         "alternative_bases": res.get("alternative_bases")})
    elif res["swap"] and res["swap"]["day_type_substitution"]:
        findings.append({"kind": "day_type_substitution", "severity": "info", "notify": False,
                         "summary": "%d of %d PDF rows equal the regular %s timetable on a %s (accepted "
                                    "substitution: Saturday-on-Sunday or a holiday)"
                                    % (res["swap"]["exact_rows_by_daytype"][res["swap"]["best_other_daytype"]], len(P),
                                       res["swap"]["best_other_daytype"], X),
                         "detector": {k: res["swap"][k] for k in ("exact_rows_by_daytype", "best_other_daytype")}})
    if offc and offc["conflict"]:
        findings.append({"kind": "official_gtfs_conflict", "severity": "warning", "notify": True,
                         "summary": "PATCO GTFS service %s for this date agrees with only %d/%d PDF trips"
                                    % (offc["dedicated"], offc["unchanged"], offc["pdf_trips"])})
    elif offc and not offc["dedicated"] and any(r["publishes"] for r in recs):
        findings.append({"kind": "official_gtfs_lacks_special", "severity": "info", "notify": False,
                         "summary": "PATCO GTFS has only its regular service %s for this date" % offc["services"]})
    res["findings"] = findings
    return res


# ------------------------------------------------------------------ band scope (--scope band, policy v3)
# Owner decisions 2026-12-24: trust what PATCO marks, show the data we are given, no verification.
#   A  partially highlighted PDF (some table has highlighted rows that do not cover the whole table): the PDF is
#      authoritative only inside each band's window (neighbouring non-highlighted row to neighbouring non-highlighted
#      row, exclusive; open at a table start/end); RailMe static everywhere else.
#   B  whole-table highlight, no highlight, or a legend colour the parser cannot see: the whole PDF.
#   C  RailMe static has no trip at all on the date (a blanked holiday): the whole PDF, whatever the highlighting.
# No reference data (PATCO GTFS, timetable PDF), no swap or base checks, no MIN_BASELINE gate. What stays outside the
# bands is only counted (info finding railme_static_drift): it never changes what is published.
BAND_EDGE_CAP_DEFAULT = None     # None = window reaches the neighbouring non-highlighted row however far (recommended)


def table_modes(P, mk=None):
    """(direction, table) -> 'none' | 'all' | 'partial' (share of marked rows)."""
    mk = mk or marked
    cnt = {}
    for p in P:
        k = (p["direction"], p.get("table") or "")
        n, m = cnt.get(k, (0, 0))
        cnt[k] = (n + 1, m + (1 if mk(p) else 0))
    return {k: ("none" if m == 0 else "all" if m == n else "partial") for k, (n, m) in sorted(cnt.items())}


def band_analysis(parsed, P, S, recs, cap=BAND_EDGE_CAP_DEFAULT, classify_by="pdf", publish_tol=0,
                  colour_agnostic=False, require_full_row=False, base_match_min=None):
    """Policy v3. Sets r['in_scope'], r['band'], r['publishes'] on every record and returns the decision.
    classify_by='pdf' (default): one class per PDF; in a partial PDF a table without any highlight contributes
    nothing (static kept for that direction). classify_by='table': such a table is used whole (test option).
    Integration options (all off by default, so earlier runs are unchanged):
      colour_agnostic   ignore the old parser's 'non-yellow highlight' warning: the class comes from the highlights the
                        (v3, any-colour) parser found, never from the legend colour.
      require_full_row  a PDF is partial only if at least one row is fully highlighted; cell-only marks (e.g. a stray
                        fill under a few cells) do not make it partial: the PDF is then used whole (no_highlight).
      base_match_min    percent (e.g. 90): in a partial PDF, if fewer than this share of the non-highlighted rows equal
                        RailMe static exactly (rows differing + RailMe trips without a row, over non-highlighted rows),
                        the PDF is a full-day special whose highlight marks something else: use it whole and notify."""
    non_yellow = [] if colour_agnostic else [w for w in parsed.get("warnings", []) if "non-yellow highlight" in w]
    modes = table_modes(P)
    cell_only = bool(require_full_row and any(m != "none" for m in modes.values())
                     and not any(p["highlighted"] for p in P))
    if not S:
        cls = "blanked_date"
    elif non_yellow:
        cls = "non_yellow_legend"
    elif cell_only:
        cls = "no_highlight"
    elif any(m == "partial" for m in modes.values()):
        cls = "partial_band"
    elif any(m == "all" for m in modes.values()):
        cls = "whole_table"
    else:
        cls = "no_highlight"
    res = {"scope": "band", "class": cls, "edge_cap_min": cap, "classify_by": classify_by,
           "table_modes": {"%s|%s" % k: v for k, v in modes.items()}, "non_yellow_legend": non_yellow[:1]}
    if colour_agnostic or require_full_row or base_match_min is not None:
        res.update(colour_agnostic=colour_agnostic, require_full_row=require_full_row, base_match_min=base_match_min,
                   cell_only_highlight=cell_only,
                   highlight_colours=sorted(set(c.get("family") or c.get("colour") for c in
                                                (parsed.get("highlight_summary") or {}).get("colours") or [])))
    findings = []
    if cls != "partial_band":
        for r in recs:
            r["band"], r["in_scope"] = None, True
            r["publishes"] = r["cls"] != "unchanged" or r["max_delta"] > publish_tol
        res.update(publish="all", bands=None, whole_pdf_changes=sum(1 for r in recs if r["publishes"]),
                   in_band_changes=None, static_drift=None, findings=findings)
        return res
    promote = {k for k, m in modes.items() if m == "none"} if classify_by == "table" else set()
    mk = (lambda p: marked(p) or (p["direction"], p.get("table") or "") in promote) if promote else marked
    off = origin_offsets(P + S)
    bands = scope_bands(P, off, cap=cap, mk=mk)
    assign_scope(recs, bands, off, publish_tol, mk=mk)
    drift = [r for r in recs if not r["in_scope"] and r["publishes"]]
    res.update(publish="in_band_only", promoted_tables=sorted("%s|%s" % k for k in promote),
               bands={d: [{"rows": b["rows"], "n_rows": b["n_rows"], "first": fmt_min(b["lo"]), "last": fmt_min(b["hi"]),
                           "window": [fmt_min(b["L"]) if b["L"] is not None else "table start",
                                      fmt_min(b["R"]) if b["R"] is not None else "table end"]}
                          for b in bl] for d, bl in bands.items()},
               whole_pdf_changes=sum(1 for r in recs if r["publishes"]),
               in_band_changes=sum(1 for r in recs if r["in_scope"] and r["publishes"]))
    pdf_rows = [r for r in drift if r["pdf"] is not None]
    static_only = [r for r in drift if r["pdf"] is None]

    def label(r):
        t = r["pdf"] or r["static"]
        o = {"cls": r["cls"], "direction": r["direction"], "first": fmt_min(t["first"])}
        if r["pdf"] is not None:
            o["pdf_row"] = r["pdf"]["row"]
        if r["static"] is not None:
            o["static_trip_id"] = r["static"]["trip_id"]
        return o
    res["static_drift"] = {"pdf_rows_differ": len(pdf_rows), "static_trips_without_row": len(static_only),
                           "outside_pdf_rows": sum(1 for p in P if not mk(p)),
                           "items": [label(r) for r in sorted(drift, key=lambda r: (
                               r["direction"], (r["pdf"] or r["static"])["first"], r["cls"]))][:20]}
    if base_match_min is not None:
        # share of the non-highlighted PDF rows that equal a RailMe static trip exactly (same stops, same minutes)
        um = [r for r in recs if r["pdf"] is not None and not mk(r["pdf"])]
        n_out = len(um)
        n_eq = sum(1 for r in um if not r["publishes"])
        pct_raw = 100.0 * n_eq / n_out if n_out else 100.0
        pct = round(pct_raw, 1)
        res["static_drift"].update(base_match_pct=pct, base_match_rows=[n_eq, n_out])
        if pct_raw < base_match_min:
            # full-day special whose highlight marks something else (e.g. 'special departures'): the whole PDF
            for r in recs:
                r["band"], r["in_scope"] = None, True
                r["publishes"] = r["cls"] != "unchanged" or r["max_delta"] > publish_tol
            res.update(**{"class": "partial_low_base_match", "publish": "all", "bands_ignored": res["bands"],
                          "bands": None, "in_band_changes": None})
            findings.append({"kind": "partial_pdf_low_base_match", "severity": "warning", "notify": True,
                             "summary": "only %d of the %d non-highlighted rows (%.1f%%, threshold %s%%) equal a "
                                        "RailMe trip (%d rows differ, %d RailMe trips have no row): the highlight "
                                        "does not mark all changes, so the whole PDF was published as a full-day "
                                        "special" % (n_eq, n_out, pct, base_match_min, len(pdf_rows),
                                                     len(static_only)),
                             "items": res["static_drift"]["items"][:10]})
            res["findings"] = findings
            return res
    if drift:
        findings.append({"kind": "railme_static_drift", "severity": "info", "notify": False,
                         "summary": "%d non-highlighted PDF rows differ from RailMe static and %d RailMe trips have no "
                                    "PDF row, outside every band window (not published: RailMe static kept there)"
                                    % (len(pdf_rows), len(static_only)),
                         "items": res["static_drift"]["items"][:10]})
    res["findings"] = findings
    return res


# ------------------------------------------------------------------ owner rule (--policy owner, decisions 2026-12-26)
# Owner: "when the non-highlighted part was not matching that day's schedule, they were not following the special
# schedule non-highlighted trains but instead follow the regular schedule ... delete trains that depart the first
# station after the first train before the highlighted section and before the first train after the highlighted
# section, and then add the train in the highlighted section to fill in the gap." Per PDF:
#   a  RailMe static has no trip on the date (blanked)                   -> the whole PDF
#   b  no fully highlighted row anywhere (no mark, or cell-only marks)   -> the whole PDF
#   c  otherwise, per direction table: each block (maximal run of consecutive marked rows) deletes every RailMe trip
#      of that direction whose first-station departure (key) is strictly between the keys of the non-highlighted
#      rows just before (P) and just after (N) the block (no such row: open to the start/end of the service day),
#      except the RailMe trains paired with P and N, and adds the block's rows. A table without a marked row is left
#      as RailMe has it. Non-highlighted rows are never published. No base-match guard, no cap, no reference data.
# Key of a row/trip = its departure at the table's first station; a row/trip that does not serve it (short turn,
# skipped first station) uses its first served station minus that station's median running time from the first
# station (origin_offsets over all PDF rows + RailMe trips of the date: trip_key()).
# Boundary pairing (never delete the neighbour's own train): every PDF row first claims an identical RailMe trip
# (same stations, same minutes; one each, rows in (direction, table, row) order, trips by (key, trip_id)). A
# neighbour row without one is paired with the nearest unclaimed RailMe trip of its direction whose key lies in the
# row's own cell of its table: at least as close to it as to the printed rows before and after it (half the printed
# gap to each adjacent row; open at a table end); ties by earlier key, then trip_id. Paired trips are not deleted.
# No such trip -> no pairing: every RailMe trip inside the window is deleted (each is nearer to a highlighted row
# than to the neighbour, i.e. one the special replaces) and the neighbour row itself is not published (info finding).
OWNER_WHOLE_CLASSES = ("blanked_date", "no_highlight", "cell_only_highlight")


def _same_trip(p, s):
    return p["direction"] == s["direction"] and p["served"] == s["served"] and \
        all(p["times"][x] == s["times"][x] for x in p["served"])


def owner_pairing(P, S, off):
    """Exact claims + neighbour pairing. Returns (claim: row-id -> trip_id, pair: row-id -> (trip_id, kind, delta),
    neighbours: set of row-ids). row-id = (direction, table, row)."""
    rid = lambda p: (p["direction"], p.get("table") or "", p["row"])  # noqa: E731
    Sd = {d: sorted([s for s in S if s["direction"] == d], key=lambda s: (trip_key(s, off), s["trip_id"]))
          for d in ("westbound", "eastbound")}
    taken, claim = set(), {}
    for p in sorted(P, key=lambda p: (p["direction"], p.get("table") or "", p["row"])):
        for s in Sd[p["direction"]]:
            if s["trip_id"] not in taken and _same_trip(p, s):
                taken.add(s["trip_id"])
                claim[rid(p)] = s["trip_id"]
                break
    groups = {}
    for p in P:
        groups.setdefault((p["direction"], p.get("table") or ""), []).append(p)
    neighbours, cell = set(), {}
    for k in sorted(groups):
        rows = sorted(groups[k], key=lambda p: p["row"])
        mk = [marked(p) for p in rows]
        for i, p in enumerate(rows):
            if mk[i]:
                continue
            if (i > 0 and mk[i - 1]) or (i + 1 < len(rows) and mk[i + 1]):
                neighbours.add(rid(p))
                kx = trip_key(p, off)
                cell[rid(p)] = (kx, None if i == 0 else trip_key(rows[i - 1], off),
                                None if i + 1 == len(rows) else trip_key(rows[i + 1], off))
    pair = {}
    for x in sorted(neighbours):
        kx, kp, kn = cell[x]
        if x in claim:
            pair[x] = (claim[x], "exact", 0)
            continue
        best = None
        for s in Sd[x[0]]:
            if s["trip_id"] in taken:
                continue
            ks = trip_key(s, off)
            if ks < kx and kp is not None and 2 * ks < kx + kp:
                continue
            if ks > kx and kn is not None and 2 * ks > kx + kn:
                continue
            c = (abs(ks - kx), ks, s["trip_id"])
            if best is None or c < best:
                best = c
        if best is not None:
            taken.add(best[2])
            pair[x] = (best[2], "nearest", best[1] - kx)
    return claim, pair, neighbours


def owner_analysis(parsed, P, S, recs, publish_tol=0):
    """--policy owner. Sets r['owner_act'] ('del' | 'add' | 'del_add' | 'keep' | 'none'), r['in_scope'], r['band'],
    r['publishes'] on every record and returns the decision. Published schedule = RailMe - DEL + ADD; a block row whose
    classify() partner is an identical deleted RailMe trip is left alone ('keep', same result)."""
    modes = table_modes(P)
    any_mark = any(m != "none" for m in modes.values())
    full_row = any(p["highlighted"] for p in P)
    if not S:
        cls = "blanked_date"
    elif not any_mark:
        cls = "no_highlight"
    elif not full_row:
        cls = "cell_only_highlight"
    elif any(m == "partial" for m in modes.values()):
        cls = "partial_band"
    else:
        cls = "whole_table"   # every table with a mark is fully marked (a table without one stays RailMe)
    res = {"scope": "owner", "class": cls, "table_modes": {"%s|%s" % k: v for k, v in modes.items()},
           "publish_tol": publish_tol}
    findings = []
    off = origin_offsets(P + S)
    rid = lambda p: (p["direction"], p.get("table") or "", p["row"])  # noqa: E731
    if cls in OWNER_WHOLE_CLASSES:
        dele = {s["trip_id"] for s in S}
        add = {rid(p) for p in P}
        blocks = None
        pair, neighbours = {}, set()
    else:
        claim, pair, neighbours = owner_pairing(P, S, off)
        protected = {v[0] for v in pair.values()}
        groups = {}
        for p in P:
            groups.setdefault((p["direction"], p.get("table") or ""), []).append(p)
        blocks = {"westbound": [], "eastbound": []}
        dele, add = set(), set()
        for (d, table) in sorted(groups):
            rows = sorted(groups[(d, table)], key=lambda p: p["row"])
            i = 0
            while i < len(rows):
                if not marked(rows[i]):
                    i += 1
                    continue
                j = i
                while j + 1 < len(rows) and marked(rows[j + 1]):
                    j += 1
                prv = rows[i - 1] if i > 0 else None
                nxt = rows[j + 1] if j + 1 < len(rows) else None
                L = None if prv is None else trip_key(prv, off)
                R = None if nxt is None else trip_key(nxt, off)
                inside = [s for s in S if s["direction"] == d and (L is None or L < trip_key(s, off))
                          and (R is None or trip_key(s, off) < R)]
                kept = sorted(s["trip_id"] for s in inside if s["trip_id"] in protected)
                gone = sorted(s["trip_id"] for s in inside if s["trip_id"] not in protected)
                dele.update(gone)
                for p in rows[i:j + 1]:
                    add.add(rid(p))

                def nb(x):
                    if x is None:
                        return None
                    pr = pair.get(rid(x))
                    o = {"row": x["row"], "key": fmt_min(trip_key(x, off))}
                    if pr is None:
                        o.update(paired=None)
                    else:
                        o.update(paired=pr[0], kind=pr[1], delta_min=pr[2])
                    return o
                blk = rows[i:j + 1]
                gs = [s for s in inside if s["trip_id"] not in protected]
                blocks[d].append({"table": table, "rows": [rows[i]["row"], rows[j]["row"]], "n_rows": j - i + 1,
                                  "first": fmt_min(min(p["first"] for p in blk)),
                                  "last": fmt_min(max(p["last"] for p in blk)),
                                  "_first": min(p["first"] for p in blk), "_last": max(p["last"] for p in blk),
                                  "_del_first": min((s["first"] for s in gs), default=None),
                                  "_del_last": max((s["last"] for s in gs), default=None),
                                  "window": [fmt_min(L) if L is not None else "service start",
                                             fmt_min(R) if R is not None else "service end"],
                                  "prev": nb(prv), "next": nb(nxt), "railme_deleted": len(gone),
                                  "railme_protected": kept})
                i = j + 1
    for r in recs:
        p, s = r["pdf"], r["static"]
        pa = p is not None and rid(p) in add
        sd = s is not None and s["trip_id"] in dele
        if pa and sd and r["cls"] == "unchanged" and r["max_delta"] <= publish_tol:
            act = "keep"
        elif pa and sd:
            act = "del_add"
        elif pa:
            act = "add"
        elif sd:
            act = "del"
        else:
            act = "none"
        r["owner_act"] = act
        r["band"] = None
        r["in_scope"] = pa or sd
        r["publishes"] = act in ("del", "add", "del_add")
    n_del = sum(1 for r in recs if r["owner_act"] in ("del", "del_add"))
    n_add = sum(1 for r in recs if r["owner_act"] in ("add", "del_add"))
    # a block row published NEW while its own classify() partner stays (partner outside the window or paired with a
    # neighbour): the literal rule shows both trains
    dup = [r for r in recs if r["owner_act"] == "add" and r["static"] is not None]
    res.update(publish="all" if cls in OWNER_WHOLE_CLASSES else "owner_blocks", railme_deleted=n_del, pdf_added=n_add,
               left_alone=sum(1 for r in recs if r["owner_act"] == "keep"), add_with_partner_kept=len(dup))
    if blocks is not None:
        res["bands"] = {d: [{k: v for k, v in b.items() if not k.startswith("_")} for b in bl]
                        for d, bl in blocks.items()}
        res["_blocks"] = blocks
        nearest = sorted((x, v) for x, v in pair.items() if v[1] == "nearest")
        unpaired = sorted(x for x in neighbours if x not in pair)
        res["neighbours"] = {"total": len(neighbours), "exact": sum(1 for v in pair.values() if v[1] == "exact"),
                             "nearest": [{"direction": x[0], "row": x[2], "railme_trip": v[0], "delta_min": v[2]}
                                         for x, v in nearest],
                             "unpaired": [{"direction": x[0], "row": x[2]} for x in unpaired]}
        if nearest:
            findings.append({"kind": "owner_neighbour_nearest", "severity": "info", "notify": False,
                             "summary": "%d non-highlighted neighbour row(s) differ from RailMe; each keeps its "
                                        "nearest RailMe train (not deleted): %s" % (len(nearest), "; ".join(
                                            "%s row %s -> %s (%+d min)" % (x[0], x[2], v[0], v[2]) for x, v in nearest))})
        if unpaired:
            findings.append({"kind": "owner_neighbour_unpaired", "severity": "info", "notify": False,
                             "summary": "%d non-highlighted neighbour row(s) have no RailMe train in their cell; the "
                                        "RailMe trains inside the window are deleted and the row is not published: %s"
                                        % (len(unpaired), "; ".join("%s row %s" % (x[0], x[2]) for x in unpaired))})
        drift = [r for r in recs if not r["in_scope"] and (r["cls"] != "unchanged" or r["max_delta"] > publish_tol)]
        if drift:
            pr_ = sum(1 for r in drift if r["pdf"] is not None)
            so_ = sum(1 for r in drift if r["pdf"] is None)
            res["static_drift"] = {"pdf_rows_differ": pr_, "static_trips_without_row": so_,
                                   "outside_pdf_rows": sum(1 for p in P if rid(p) not in add)}
            findings.append({"kind": "railme_static_drift", "severity": "info", "notify": False,
                             "summary": "%d non-highlighted PDF rows differ from RailMe static and %d RailMe trips have "
                                        "no PDF row, outside every block window (not published: RailMe static kept "
                                        "there)" % (pr_, so_)})
        else:
            res["static_drift"] = {"pdf_rows_differ": 0, "static_trips_without_row": 0,
                                   "outside_pdf_rows": sum(1 for p in P if rid(p) not in add)}
    else:
        res["bands"] = None
        res["static_drift"] = None
    res["findings"] = findings
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("parsed")
    ap.add_argument("gtfs")
    ap.add_argument("--date")
    ap.add_argument("--official-gtfs")
    ap.add_argument("--tol", type=int, default=1)
    ap.add_argument("--retime-max", type=int, default=3)
    ap.add_argument("--out")
    ap.add_argument("--scope", choices=["highlight", "whole", "band"], default="highlight")
    ap.add_argument("--band-edge-cap", default="none", help="band scope: minutes, or 'none' (default)")
    ap.add_argument("--band-classify", choices=["pdf", "table"], default="pdf")
    ap.add_argument("--timetable-parsed")
    ap.add_argument("--publish-tol", type=int, default=0)
    a = ap.parse_args()
    parsed = json.load(open(a.parsed))
    date = dt.date.fromisoformat(a.date or parsed["service_date"])
    g = Gtfs(a.gtfs)
    official = Gtfs(a.official_gtfs, lenient=True) if a.official_gtfs and a.scope != "band" else None
    S = static_trips(g, g.active_services(date))
    P = pdf_trips(parsed)
    recs = classify(P, S, a.tol, a.retime_max)
    res = summarize(parsed, g, date, recs, a.tol, a.retime_max, official)
    if a.scope == "band":
        cap = None if a.band_edge_cap.lower() == "none" else int(a.band_edge_cap)
        res["scope_analysis"] = band_analysis(parsed, P, S, recs, cap, a.band_classify, a.publish_tol)
        res["scope_analysis"].setdefault("base_check", None)
        res["scope_analysis"].setdefault("out_of_band_diffs", None)
        res["scope_analysis"].setdefault("out_of_band_verdicts", None)
    else:
        tt = timetable_tables(json.load(open(a.timetable_parsed)), date) if a.timetable_parsed else {}
        hol = bool(re.search(r"christmas|newyear|new_?years|thanksgiving|holiday|july|independence|memorial|labor|"
                             r"president|mlk|juneteenth|easter", parsed.get("source_file", ""), re.I))
        res["scope_analysis"] = scope_analysis(parsed, P, S, recs, g, date, official, tt, a.scope, a.publish_tol, hol)
    js = json.dumps(res, indent=1)
    if a.out:
        with open(a.out, "w") as f:
            f.write(js)
    short = {k: res[k] for k in ("parsed", "gtfs", "date", "services", "counts", "rates", "change_windows")}
    short["highlight_sets_equal"] = res["highlight_check"]["sets_equal"]
    short["scope"] = {k: res["scope_analysis"][k] for k in ("scope", "class", "base_check", "publish", "in_band_changes",
                                                            "out_of_band_diffs", "out_of_band_verdicts")}
    print(json.dumps(short))


if __name__ == "__main__":
    main()
