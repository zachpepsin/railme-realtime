#!/usr/bin/env python3
"""Compare a parsed PATCO special-schedule PDF with RailMe's static GTFS for one service day.

classify() puts every PDF trip and every static trip of the date into one class, direction by direction:
  unchanged : PDF trip matched to a static trip_id, same stations served, |delta| <= tol minutes at every stop
  retimed   : PDF trip paired (order-preserving) with a static trip: same origin+destination terminal,
              max |delta| <= retime_max minutes over common stops, but not "unchanged" (a time differs by
              more than tol, or the served-station pattern differs)
  removed   : static trip with no PDF partner
  added     : PDF trip with no static partner

On top of the classes, one analysis decides which differences are published as TripUpdates:
  owner_analysis  the owner rule (patco_build_feed.py --policy owner, the mode the hourly job runs): each
                  highlighted block replaces the RailMe trains between its neighbouring non-highlighted rows.
                  Full rule, gates and known limits: docs/POLICY_OWNER.md.
  band_analysis   --scope band (also the build_feed presets v3i / v3i_guard): in a partially highlighted PDF, the
                  PDF inside each band window and RailMe static everywhere else; otherwise the whole PDF.
  scope_analysis  --scope highlight / whole: checks the PDF against RailMe static and PATCO's own data (PATCO GTFS,
                  timetable PDF). It publishes every difference; when the PDF looks built on the wrong base schedule,
                  only the in-band changes (--scope highlight, partial highlight) or nothing (alert only).
owner_alert_coverage() is the builder's self-check that every deleted RailMe trip runs at least partly inside an
alert window.

Usage (CLI, to inspect one PDF by hand; the owner rule runs only through patco_build_feed.py):
  python -I patco_special_diff.py PARSED.json GTFS_DIR [--date YYYY-MM-DD] [--official-gtfs DIR]
                                  [--tol 1] [--retime-max 3] [--out OUT.json]
                                  [--scope highlight|whole|band] [--band-edge-cap N|none] [--band-classify pdf|table]
                                  [--timetable-parsed TT.json] [--publish-tol 0]
  --date defaults to the parse's service_date. Prints a short JSON summary; --out writes the full result.

Library use: patco_build_feed.py and patco_validate_feed.py import this module (Gtfs, static_trips, pdf_trips,
classify, summarize, the analyses above, fmt_min, ...).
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
    """Minutes since service-day midnight -> the alert text style '9:25pm' (24:13 -> '12:13am')."""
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
    for ti, D in enumerate(parsed["directions"]):
        if table and D["table"] != table:
            continue
        for t in D["trips"]:
            times = {s: _hm(v) for s, v in t["times"].items() if v is not None}
            if not times:
                continue
            names = [s for s in ORDER[D["direction"]] if s in times]
            # tidx: index of the printed table in the parse. Two tables of one direction may share a title (or both
            # have none) and restart their row numbers at 1; the owner rule keys rows by (direction, table, row,
            # tidx) so that such rows never collide.
            out.append({"direction": D["direction"], "table": D.get("table"), "tidx": ti, "row": t["row"], "times": times,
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
    """Return a list of records, one per PDF trip and one per removed static trip:
    {cls, direction, pdf, static} plus max_delta and deltas for unchanged/retimed, pattern_change for retimed."""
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
        # cost of leaving a trip unpaired; pairing cost = max |delta| (<= retime_max), +0.5 if served stations differ
        U = float(retime_max)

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
#                              towards the neighbouring non-highlighted row (on past PDFs, deletions at a band edge sat
#                              4-19 min from the band; open table ends are not capped: e.g. early end of service 08/09)
PAIR_EXPLAIN_MIN = 10        # a missing static trip next to an explained PDF row (same origin/dest) is the same train
OFFICIAL_CONFIRM = 0.90      # PDF agreement with a dedicated PATCO-GTFS service for the date that counts as confirmed
DOMINANCE_MIN_SHARE = 0.5    # swap: another regular day type explains >= half the PDF rows ...
DOMINANCE_MARGIN = 0.2       # ... and >= 20% of the rows more than the date's own day type does
SCATTER_MAX_ITEMS = 2        # swap: a change window with <= 2 changed items is an isolated difference ...
SCATTER_MIN_RUNS = 3         # ... and >= 3 of them mean the differences are scattered, not windows
WHOLE_SWAP_SHARE = 0.10      # --scope whole, partial PDF: unexplained outside share that counts as a wholesale swap
STALE_MIN_ROWS = 8           # swap: >= 8 PDF rows equal an OLDER regular service and no current one (real PDFs: at
#                              most 5 [2026-03-20, partial, in-band], 0 on every real PDF that cannot be scoped; a
#                              test PDF built on an old base: 14)
# Saturday service on a Sunday is deliberate PATCO practice (PATCO GTFS v24 'Sunday B' on 12/20 equals the regular
# Saturday on 114 of 118 trips; the Flower Show Sunday 2026-03-01 and the TW_2026-12-27 PDF both run the Saturday
# timetable).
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
    """In scope: a record whose PDF row is marked (highlighted row or cell; its static partner follows it), or a
    static trip with no PDF partner whose key lies inside a band's scope. Static trips matched to a non-highlighted
    row are out of scope. mk: row predicate (default marked())."""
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
    A dedicated PATCO-GTFS service that agrees (>= 90%) confirms the PDF and suppresses the last three rules."""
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


# ------------------------------------------------------------------ band scope (--scope band)
# Used by --scope band and by the patco_build_feed.py presets v3i / v3i_guard (not by --policy owner, see below).
# Owner decisions 2026-12-24: trust what PATCO marks, show the data we are given, no verification.
#   A  partially highlighted PDF (some table has highlighted rows that do not cover the whole table): the PDF is
#      authoritative only inside each band's window (neighbouring non-highlighted row to neighbouring non-highlighted
#      row, exclusive; open at a table start/end); RailMe static everywhere else.
#   B  whole-table highlight, no highlight, or a legend colour the parser cannot see: the whole PDF.
#   C  RailMe static has no trip at all on the date (a blanked holiday): the whole PDF, whatever the highlighting.
# No reference data (PATCO GTFS, timetable PDF), no swap or base checks, no MIN_BASELINE_KEPT gate (patco_build_feed).
# What stays outside the bands is only counted (info finding railme_static_drift): it never changes what is published.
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
    """--scope band. Sets r['in_scope'], r['band'], r['publishes'] on every record and returns the decision.
    classify_by='pdf' (default): one class per PDF; in a partial PDF a table without any highlight contributes
    nothing (static kept for that direction). classify_by='table': such a table is used whole (test option).
    Options (all off by default):
      colour_agnostic   ignore the old parser's 'non-yellow highlight' warning: the class comes from the highlights the
                        parser found (parser v3 sees any colour), never from the legend colour.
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


# ------------------------------------------------------------------ owner rule (patco_build_feed.py --policy owner)
# The owner's rule (owner decisions 2026-12-26). Full description, gates and known limits: docs/POLICY_OWNER.md.
# Owner: "when the non-highlighted part was not matching that day's schedule, they were not following the special
# schedule non-highlighted trains but instead follow the regular schedule ... delete trains that depart the first
# station after the first train before the highlighted section and before the first train after the highlighted
# section, and then add the train in the highlighted section to fill in the gap." Per PDF:
#   a  RailMe static has no trip on the date (blanked)                   -> the whole PDF
#   b  no fully highlighted row anywhere (no mark, or cell-only marks)   -> the whole PDF
#   c  otherwise, per direction: each block (maximal run of consecutive marked rows) deletes every RailMe trip of that
#      direction whose key is strictly between the keys of the non-highlighted rows just before (P) and just after
#      (N) the block (no such row: open to the start/end of the service day), except the RailMe trains paired with P
#      and N, and adds the block's rows. A direction without a marked row is left as RailMe has it. Non-highlighted
#      rows are never published. No base-match guard, no cap, no reference data.
# A direction with no table in the PDF is left exactly as RailMe has it, also in the whole-PDF classes.
# Key of a row/trip = its departure at the direction's first station (Lindenwold westbound, 15/16th & Locust
# eastbound); a row/trip that does not serve it (short turn, skipped first station) uses its first served station
# minus that station's median running time from the first station (origin_offsets over all PDF rows + RailMe trips of
# the date: trip_key()). A PDF row's key is also checked for a first-cell typo (robust_key, constants below).
# One sequence per direction: every table of a direction is concatenated and ordered by robust key (then table order,
# then printed row) before blocks are formed (owner_sequences). Tables are not merged when two tables of one direction
# print different dates or weekdays in their titles (merge_blocked: alert only + notification).
# Boundary pairing (never delete the neighbour's own train): every PDF row first claims an identical RailMe trip
# (same stations, same minutes; one each, rows in row-id order, trips by (key, trip_id)). A neighbour row without one
# is paired with the nearest unclaimed RailMe trip of its direction whose key lies in the row's own cell of its
# sequence: at least as close to it as to the rows before and after it (half the gap to each adjacent row; open at a
# sequence end); ties by earlier key, then trip_id. Paired trips are not deleted. No such trip -> no pairing: every
# RailMe trip inside the window is deleted (each is nearer to a highlighted row than to the neighbour, i.e. one the
# special replaces) and the neighbour row itself is not published (notification owner_neighbour_unpaired).
OWNER_WHOLE_CLASSES = ("blanked_date", "no_highlight", "cell_only_highlight")
# First-cell typo check (robust_key): a row's first-station cell is checked against the keys implied by its next
# KEY_FIX_STATIONS served stations (station time minus that station's median offset in the PDF itself). Only when the
# first cell is more than KEY_FIX_TOL minutes from each of them while they agree within KEY_AGREE_TOL is the cell
# treated as a typo for the row's key. Stations next to the origin are used because PATCO's trackwork slow zones show
# up further down the line (past special PDFs: 0 of 7369 rows deviate at the 2nd or 3rd served station, deviations
# start at the 4th). The printed times are never changed: a highlighted row is still published exactly as printed.
KEY_FIX_STATIONS = 2
KEY_FIX_TOL = 2
KEY_AGREE_TOL = 1
_WEEKDAY_NAMES = ("MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY")
_MONTH_NAMES = ("JANUARY", "FEBRUARY", "MARCH", "APRIL", "MAY", "JUNE", "JULY", "AUGUST", "SEPTEMBER", "OCTOBER",
                "NOVEMBER", "DECEMBER")
# Dates in table titles: M/D, also when a year follows (12/2/26, 12/2/2026); month names, also abbreviated (DEC, DEC.,
# SEPT), with the day also as an ordinal (DECEMBER 2ND)
_TITLE_MD_RE = re.compile(r"(?<![\d/])(\d{1,2})/(\d{1,2})(?:/(?:\d{4}|\d{2}))?(?![\d/])")
_TITLE_MONTH_RE = re.compile(r"\b(JAN(?:UARY)?|FEB(?:RUARY)?|MAR(?:CH)?|APR(?:IL)?|MAY|JUNE?|JULY?|AUG(?:UST)?|"
                             r"SEPT?(?:EMBER)?|OCT(?:OBER)?|NOV(?:EMBER)?|DEC(?:EMBER)?)\.?\s+(\d{1,2})(?:ST|ND|RD|TH)?\b")
OWNER_MIDNIGHT_LATE_MIN = 22 * 60   # a table of a direction that ends at/after 22:00 ...
OWNER_MIDNIGHT_EARLY_MIN = 3 * 60   # ... followed by a table of that direction starting before 03:00 (printed 00:xx)
# two rows of one direction in different tables whose robust keys are at most this far apart are one train printed
# at both sides of a table join (PATCO never runs two trains of one direction 1 minute apart)
OWNER_NEAR_REPEAT_MIN = 1
OWNER_JOIN_CLOSE_MIN = 3   # rows this close at a table join (one highlighted) are notified
# a corrected neighbour read as printed (a regular train slowed from its 2nd station) must pair a RailMe train at its
# printed departure: exactly, or within this many minutes when its other cells are not one RailMe train
# (as_printed_slow_reading)
OWNER_AS_PRINTED_DRIFT_MIN = 1


def _same_trip(p, s):
    return p["direction"] == s["direction"] and p["served"] == s["served"] and \
        all(p["times"][x] == s["times"][x] for x in p["served"])


def _rid(p):
    """Row id, unique within one parse: (direction, table title, row, table index). The table index tells apart two
    tables of one direction that share a title (or have none) and both number their rows from 1. It comes last, so
    sorting by row id orders rows by direction, title and row first."""
    return (p["direction"], p.get("table") or "", p["row"], p.get("tidx", 0))


def _tkey(p):
    """The printed table a row belongs to: (direction, table index)."""
    return (p["direction"], p.get("tidx", 0))


def robust_key(p, off, off_pdf):
    """(key, correction or None) of a PDF row. key = trip_key(p, off), unless the cell of the row's first served
    station disagrees with the keys implied by its next KEY_FIX_STATIONS served stations (time minus the station's
    median offset from the first station in the PDF, off_pdf) by more than KEY_FIX_TOL each, while those implied
    keys agree within KEY_AGREE_TOL: then the key is moved by the difference (the first cell is taken as a typo).
    Only the key moves; the row's printed times are not changed.
    Majority step: a highlighted row (marked) is corrected only when more than half of its cells agree (within
    KEY_FIX_TOL) with the key its 2nd station implies; otherwise it keeps its printed key and first_cell_suspect
    notifies (it is published exactly as printed either way). A row that is not highlighted (a block's neighbour,
    which decides which RailMe trains the block replaces) keeps its printed key only when more than half of its cells
    agree with its FIRST cell (then its 2nd and 3rd cells carry a 2-cell typo). Otherwise its key moves, also when a
    slow zone further down leaves half or fewer of its cells agreeing with the 2nd station: keeping the typo key there
    would pair the neighbour with the wrong RailMe train, silently."""
    raw = trip_key(p, off)
    d = p["direction"]
    names = [s for s in ORDER[d] if s in p["times"]]
    use = names[:1 + KEY_FIX_STATIONS]
    if len(use) < 1 + KEY_FIX_STATIONS or any((d, s) not in off_pdf for s in use):
        return raw, None
    k0 = p["times"][use[0]] - off_pdf[(d, use[0])]
    ks = [p["times"][s] - off_pdf[(d, s)] for s in use[1:]]
    if max(ks) - min(ks) > KEY_AGREE_TOL or not all(abs(k0 - k) > KEY_FIX_TOL for k in ks):
        return raw, None
    # Majority step (see the docstring): when the 2nd and 3rd cells are both off and most other cells agree with the
    # first cell, the first cell is right and nothing moves.
    allk = [p["times"][s] - off_pdf[(d, s)] for s in names if (d, s) in off_pdf]
    if marked(p):
        if 2 * sum(1 for k in allk if abs(k - ks[0]) <= KEY_FIX_TOL) <= len(allk):
            return raw, None
    elif 2 * sum(1 for k in allk if abs(k - k0) <= KEY_FIX_TOL) > len(allk):
        return raw, None
    key = raw + ks[0] - k0
    return key, {"direction": d, "table": p.get("table") or "", "row": p["row"], "cell": use[0],
                 "printed": fmt_min(p["times"][use[0]]), "raw_key": fmt_min(raw), "key": fmt_min(key),
                 "implied_by": {s: fmt_min(k + raw - k0) for s, k in zip(use[1:], ks)}}


def first_cell_suspect(p, off_pdf):
    """The first-cell test of robust_key without its majority step: the row's first cell is more than KEY_FIX_TOL
    from both keys its next KEY_FIX_STATIONS stations imply (while those agree within KEY_AGREE_TOL). The owner rule
    runs it on published rows that robust_key did not correct because of the majority step (a typo in a row that also
    has a slow zone further down, or a train really slowed from its 2nd station). Returns a description or None.
    Used only for a notification; nothing is moved or changed."""
    d = p["direction"]
    names = [s for s in ORDER[d] if s in p["times"]]
    use = names[:1 + KEY_FIX_STATIONS]
    if len(use) < 1 + KEY_FIX_STATIONS or any((d, s) not in off_pdf for s in use):
        return None
    k0 = p["times"][use[0]] - off_pdf[(d, use[0])]
    ks = [p["times"][s] - off_pdf[(d, s)] for s in use[1:]]
    if max(ks) - min(ks) > KEY_AGREE_TOL or not all(abs(k0 - k) > KEY_FIX_TOL for k in ks):
        return None
    return {"direction": d, "table": p.get("table") or "", "row": p["row"], "cell": use[0],
            "printed": fmt_min(p["times"][use[0]]),
            "implied_by": {s: fmt_min(p["times"][use[0]] + k - k0) for s, k in zip(use[1:], ks)}}


def _confirmed_by_railme(p, cell, S):
    """True when every cell of row p except `cell` equals the time of one RailMe trip of its direction serving the
    same stations: the row is that RailMe train with a typo in `cell`."""
    rest = [x for x in p["served"] if x != cell]
    return any(s["direction"] == p["direction"] and s["served"] == p["served"]
               and all(s["times"][x] == p["times"][x] for x in rest) for s in S)


def printed_rows(parsed):
    """{(table index, row): the row number PATCO printed}. When a column time goes backwards the parser re-sorts that
    table's rows by projected departure and renumbers them (parse flag row_order, finding pdf_printed_as_given);
    every trip of such a table keeps its printed number in 'printed_row'. A slowed row
    that meets or passes the next train is moved to its slowed place by that sort, so the owner rule's printed-order
    tests (printed_order_bounds, the reorder gate) use this map, not the parse order. Tables that were not re-sorted
    are not in the map (their row numbers are the printed ones)."""
    out = {}
    for ti, D in enumerate((parsed or {}).get("directions") or []):
        for t in D.get("trips") or []:
            pr = t.get("printed_row")
            if isinstance(pr, int) and not isinstance(pr, bool):
                out[(ti, t["row"])] = pr
    return out


def _prow(p, prow):
    """Printed-order sort key of a row: (printed row number, row) (printed_rows)."""
    return ((prow or {}).get((p.get("tidx", 0), p["row"]), p["row"]), p["row"])


def printed_order_list(p, P, prow=None, order=None):
    """The rows printed around row p, in printed order. order None: p's own printed table (same direction and table
    index). order {"blocked": directions whose tables are not merged (owner_sequences date_conflicts), "dropped": row
    ids owner_sequences dropped (exact repeats at a join, marked_kept near repeats)}: where the tables of p's
    direction are merged into one timetable, ONE list for the direction (tables in printed order, then printed row;
    dropped rows left out, p itself always in), as the reorder gate reads it; a blocked direction keeps one list per
    table."""
    if order is not None and p["direction"] not in order.get("blocked", ()):
        drop = order.get("dropped") or ()
        return sorted((q for q in P if q["direction"] == p["direction"] and (q is p or _rid(q) not in drop)),
                      key=lambda q: (q.get("tidx", 0),) + _prow(q, prow))
    return sorted((q for q in P if _tkey(q) == _tkey(p)), key=lambda q: _prow(q, prow))


def printed_order_bounds(p, P, off, rkey, prow=None, order=None):
    """The keys of the rows printed just before and just after row p (printed_order_list: p's own printed table, or
    with `order` the direction's joined printed list). Returns (lo, hi, prev_row, next_row); lo/hi is None at a list
    end (open). lo is the smaller of the previous row's key as printed and its robust key, hi the larger of the next
    row's two keys: the widest interval any reading of those two rows allows.
    Printed order is the order on the PDF page (printed_rows / prow), also when the parser re-sorted the table."""
    rows = printed_order_list(p, P, prow, order)
    i = next(n for n, q in enumerate(rows) if q is p)
    prv = rows[i - 1] if i > 0 else None
    nxt = rows[i + 1] if i + 1 < len(rows) else None
    lo = None if prv is None else min(trip_key(prv, off), rkey[_rid(prv)])
    hi = None if nxt is None else max(trip_key(nxt, off), rkey[_rid(nxt)])
    return lo, hi, prv, nxt


def as_printed_in_printed_order(p, P, off, rkey, prow=None, order=None):
    """True when the key of row p as printed (trip_key, before any robust_key correction) lies strictly between the
    printed rows next to it (printed_order_bounds; open at a list end). A row whose 2nd and later cells are really
    late (a train slowed right after its first station) is printed in the place of the departure it prints, so this
    is always True for it. A first-cell typo of one or more headways (e.g. an hour digit, 15:10 for 14:10) puts the
    key as printed at or past the printed row next to it: False, the printed order rules out the as-printed reading.
    The bounds stay strict also when the row next to it is highlighted (a known limit, docs/POLICY_OWNER.md): a first
    cell printed in the same minute as the highlighted row above it is most often that row's time copied (e.g.
    highlighted 17:25 above a regular row printed 17:25, 17:46, ...; the 17:45 train runs), and two trains of one
    direction cannot leave a station in the same minute on PATCO's line. Counting a tie with a highlighted row as in
    order would turn that correct, published case into alert only. The opposite case (a really slowed row printed in
    the same minute as an inserted extra train) is therefore read as a typo: published wrong, but notified
    (owner_neighbour_key_corrected / owner_neighbour_unpaired).
    Printed order is the order on the PDF page (prow, printed_rows). With `order`, the rows around p come from the
    direction's joined printed list (printed_order_list)."""
    lo, hi, _pv, _nx = printed_order_bounds(p, P, off, rkey, prow, order)
    k = trip_key(p, off)
    return (lo is None or lo < k) and (hi is None or k < hi)


def as_printed_slow_reading(p, P, off, rkey, raw_pair, confirmed, prow=None, order=None):
    """Can row p (a non-highlighted neighbour whose first-station key robust_key corrected) be read as printed, i.e.
    as a regular train that leaves its first station at the printed time and is late from its 2nd station on (a slow
    zone right after the first station)? Only when all three hold:
      later    the corrected key is later than the key as printed. A train can be slowed; it cannot be ahead of its
               timetable from the 2nd station on (the correction is more than KEY_FIX_TOL, so the times would go
               backwards along the row): a first cell later than its next stations imply is a typo;
      in order the key as printed lies strictly between the rows printed just before and after it in its own table,
               or (with `order`) in the direction's joined printed list where its tables are merged
               (as_printed_in_printed_order). A typo of one or more headways (an hour digit, 20/30/60 min) lands at
               or past a printed neighbour row;
      regular  the key as printed pairs a RailMe train (raw_pair, the pairing with the key as printed): with delta
               0, or within OWNER_AS_PRINTED_DRIFT_MIN when the row's other cells are not one RailMe train
               (confirmed False). A non-highlighted row is a regular train; with no RailMe train at its printed
               departure the as-printed reading would be a train RailMe does not run.
    Returns (possible, why) with why = {"later": .., "in_order": .., "regular": ..}."""
    k_raw = trip_key(p, off)
    later = rkey[_rid(p)] > k_raw
    in_order = as_printed_in_printed_order(p, P, off, rkey, prow, order)
    dl = None if raw_pair is None else abs(raw_pair[2])
    regular = dl is not None and (dl == 0 or (not confirmed and dl <= OWNER_AS_PRINTED_DRIFT_MIN))
    return later and in_order and regular, {"later": later, "in_order": in_order, "regular": regular}


def table_title_day(title):
    """(month/day or None, weekday names) printed in a direction table's title, e.g. 'WEDNESDAY, 12/2' ->
    ((12, 2), ('WEDNESDAY',)); 'MONDAY through FRIDAY' -> (None, ('MONDAY', 'FRIDAY'))."""
    t = (title or "").upper()
    m = _TITLE_MD_RE.search(t)
    md = (int(m.group(1)), int(m.group(2))) if m else None
    if md is None:
        m = _TITLE_MONTH_RE.search(t)
        md = ([n[:3] for n in _MONTH_NAMES].index(m.group(1)[:3]) + 1, int(m.group(2))) if m else None
    wd = tuple(w for w in _WEEKDAY_NAMES if re.search(r"\b%s\b" % w, t))
    return md, wd


def owner_sequences(P, off, off_pdf, extra=None, prow=None):
    """The ordered rows the owner rule walks, one sequence per direction: all tables of a direction concatenated and
    ordered by robust key, then table order (first appearance), then printed row. Two tables of one direction that
    print different dates or weekdays in their titles are not merged (one sequence per table, in row order) and are
    reported in date_conflicts. Tables are told apart by their index in the parse (tidx), never by title alone.
    Returns (seqs {(direction, group): [rows]}, rkey {row-id: key}, fixes {row-id: correction}, date_conflicts,
    tables {direction: [table names]}).
    Where the tables of one direction are merged:
      - a row that repeats another table's row exactly (same stations, same minutes: one train cannot run twice,
        e.g. a continuation table that repeats the last row of the previous one) is dropped from the sequence; a
        marked copy wins over an unmarked one (repeats);
      - two rows of different tables that are next to each other in key order with robust keys at most
        OWNER_NEAR_REPEAT_MIN apart (not exact repeats) are one train printed twice with different times. One marked,
        one not: the marked copy is kept and the other dropped (marked_kept, near_repeats). Both marked:
        near_conflicts (both_marked; the caller publishes an alert only). Neither marked: both kept (both_kept,
        near_repeats). One marked, one not, and only a CORRECTED first-station key makes them near (as printed they
        leave more than OWNER_NEAR_REPEAT_MIN apart): near_conflicts with resolution key_corrected (alert only) when
        the unmarked copy can be a separate train slowed from its 2nd station (_near_slow_possible); otherwise
        marked_kept as above (one train printed twice, a first-cell typo in one copy);
      - two such rows more than OWNER_NEAR_REPEAT_MIN and at most OWNER_JOIN_CLOSE_MIN apart, one of them marked,
        are both kept and reported (join_close).
    extra (a dict, optional) receives: repeats [...], dropped {row-ids}, midnight [...] (a later table of a direction
    that starts before 03:00 after an earlier one that ends at/after 22:00: printed 00:xx after midnight),
    duplicate_ids [...] (two rows with one row id: a parser fault), near_repeats [...], near_conflicts [...] and
    join_close [...].
    prow: printed_rows (printed order of re-sorted tables)."""
    tables, tids = {}, {}
    for p in P:
        lst = tables.setdefault(p["direction"], [])
        if (p.get("table") or "") not in lst:
            lst.append(p.get("table") or "")
        tl = tids.setdefault(p["direction"], [])
        if p.get("tidx", 0) not in tl:
            tl.append(p.get("tidx", 0))
    rkey, fixes = {}, {}
    seen_ids, dup_ids = set(), []
    for p in P:
        k, fx = robust_key(p, off, off_pdf)
        if _rid(p) in seen_ids:
            dup_ids.append(_rid(p))
        seen_ids.add(_rid(p))
        rkey[_rid(p)] = k
        if fx is not None:
            fixes[_rid(p)] = fx
    conflicts = []
    for d in sorted(tables):
        info = [(n, table_title_day(n)) for n in tables[d]]
        for i in range(len(info)):
            for j in range(i + 1, len(info)):
                (a, (ma, wa)), (b, (mb, wb)) = info[i], info[j]
                if (ma and mb and ma != mb) or (wa and wb and set(wa) != set(wb)):
                    conflicts.append({"direction": d, "tables": [a, b],
                                      "dates": ["%d/%d" % x if x else None for x in (ma, mb)],
                                      "weekdays": [list(wa), list(wb)]})
    seqs, repeats, dropped, midnight = {}, [], set(), []
    near, near_conf, close = [], [], []
    for d in sorted(tables):
        rows = [p for p in P if p["direction"] == d]
        pos = {t: i for i, t in enumerate(tids[d])}
        if len(tids[d]) > 1:   # tables in printed order: a later one that starts just after midnight
            by_t = {t: [p for p in rows if p.get("tidx", 0) == t] for t in tids[d]}
            for a_, b_ in zip(tids[d], tids[d][1:]):
                la = max(p["last"] for p in by_t[a_])
                fb = min(p["first"] for p in by_t[b_])
                if la >= OWNER_MIDNIGHT_LATE_MIN and fb < OWNER_MIDNIGHT_EARLY_MIN:
                    midnight.append({"direction": d, "tables": [by_t[a_][0].get("table") or "",
                                                                by_t[b_][0].get("table") or ""],
                                     "table_index": [a_, b_], "first_table_ends": fmt_min(la),
                                     "next_table_starts": fmt_min(fb)})
        if any(c["direction"] == d for c in conflicts):
            for t in tids[d]:
                grp = [p for p in rows if p.get("tidx", 0) == t]
                seqs[(d, "%d|%s" % (t, grp[0].get("table") or ""))] = sorted(grp, key=lambda p: p["row"])
        else:
            if len(tids[d]) > 1:   # one train printed in two tables (continuation repeat) counts once
                first = {}
                for p in sorted(rows, key=lambda p: (pos[p.get("tidx", 0)], p["row"])):
                    sig = tuple(sorted(p["times"].items()))
                    q = first.get(sig)
                    if q is None:
                        first[sig] = p
                        continue
                    if q.get("tidx", 0) == p.get("tidx", 0):
                        continue   # a repeat inside one printed table: the parser's typo rule decides (as printed)
                    keep, drop = (p, q) if (marked(p) and not marked(q)) else (q, p)
                    first[sig] = keep
                    dropped.add(_rid(drop))
                    repeats.append({"direction": d, "times": "%s-%s" % (fmt_min(p["first"]), fmt_min(p["last"])),
                                    "kept": {"table": keep.get("table") or "", "row": keep["row"],
                                             "marked": marked(keep)},
                                    "dropped": {"table": drop.get("table") or "", "row": drop["row"],
                                                "marked": marked(drop)}})
            if len(tids[d]) > 1:   # one train at both sides of a join, printed with different times
                cand = sorted([p for p in rows if _rid(p) not in dropped],
                              key=lambda p: (rkey[_rid(p)], pos[p.get("tidx", 0)], p["row"]))
                for a_, b_ in zip(cand, cand[1:]):
                    if a_.get("tidx", 0) == b_.get("tidx", 0) or _rid(a_) in dropped or _rid(b_) in dropped:
                        continue
                    if abs(rkey[_rid(a_)] - rkey[_rid(b_)]) > OWNER_NEAR_REPEAT_MIN:
                        if abs(rkey[_rid(a_)] - rkey[_rid(b_)]) <= OWNER_JOIN_CLOSE_MIN and (marked(a_) or marked(b_)):
                            # both kept, but the owner is told (one train printed twice?)
                            close.append({"direction": d, "rows": [
                                {"table": x.get("table") or "", "row": x["row"], "marked": marked(x),
                                 "times": "%s-%s" % (fmt_min(x["first"]), fmt_min(x["last"]))} for x in (a_, b_)],
                                "gap_min": abs(rkey[_rid(a_)] - rkey[_rid(b_)])})
                        continue

                    def desc(x):
                        return {"table": x.get("table") or "", "row": x["row"], "marked": marked(x),
                                "times": "%s-%s" % (fmt_min(x["first"]), fmt_min(x["last"])),
                                "key": fmt_min(rkey[_rid(x)])}
                    ent = {"direction": d, "rows": [desc(a_), desc(b_)]}
                    if marked(a_) and marked(b_):
                        ent["resolution"] = "both_marked"
                        near_conf.append(ent)
                    elif (marked(a_) or marked(b_)) and (_rid(a_) in fixes or _rid(b_) in fixes) and \
                            abs(trip_key(a_, off) - trip_key(b_, off)) > OWNER_NEAR_REPEAT_MIN and \
                            _near_slow_possible(b_ if marked(a_) else a_, rows, off, rkey, fixes, pos, dropped, prow):
                        # Only the CORRECTED first-station key of one copy makes the two rows near: as printed they
                        # leave far apart. That is a first-cell typo of one train printed twice, or a separate
                        # (non-highlighted) train slowed from its 2nd station that must keep its RailMe train. The two
                        # readings give different blocks: alert only (as both_marked), but only when the second
                        # reading is possible (_near_slow_possible); otherwise marked_kept below.
                        ent["resolution"] = "key_corrected"
                        near_conf.append(ent)
                    elif marked(a_) or marked(b_):
                        keep, drop = (a_, b_) if marked(a_) else (b_, a_)
                        dropped.add(_rid(drop))
                        ent.update(resolution="marked_kept", kept=desc(keep), dropped=desc(drop))
                        near.append(ent)
                    else:
                        ent["resolution"] = "both_kept"
                        near.append(ent)
            seqs[(d, "")] = sorted([p for p in rows if _rid(p) not in dropped],
                                   key=lambda p: (rkey[_rid(p)], pos[p.get("tidx", 0)], p["row"]))
    if extra is not None:
        extra.update(repeats=repeats, dropped=dropped, midnight=midnight, duplicate_ids=dup_ids,
                     near_repeats=near, near_conflicts=near_conf, join_close=close)
    return seqs, rkey, fixes, conflicts, tables


def _near_slow_possible(u, rows, off, rkey, fixes, pos, dropped, prow=None):
    """Can the unmarked copy u of a near repeat at a table join be a separate train slowed from its 2nd station
    (as_printed_slow_reading's 'later' and 'in order' tests)? Only when robust_key corrected u's OWN first cell to a
    LATER key (a train can be slowed, not ahead of its timetable) and u's key as printed lies strictly between the
    rows printed around it in the direction's joined printed list (tables in printed order, then printed row; rows
    already dropped left out). A first cell later than its next stations imply (a typo), or a copy out of the joined
    printed order, is one train printed twice (marked_kept)."""
    x = _rid(u)
    k = trip_key(u, off)
    if x not in fixes or not rkey[x] > k:
        return False
    lst = sorted((q for q in rows if q is u or _rid(q) not in dropped),
                 key=lambda q: (pos[q.get("tidx", 0)],) + _prow(q, prow))
    i = next(n for n, q in enumerate(lst) if q is u)
    lo = None if i == 0 else min(trip_key(lst[i - 1], off), rkey[_rid(lst[i - 1])])
    hi = None if i + 1 == len(lst) else max(trip_key(lst[i + 1], off), rkey[_rid(lst[i + 1])])
    return (lo is None or lo < k) and (hi is None or k < hi)


def nonmonotonic_keys(P, off, rkey):
    """Places where a printed table's keys go backwards in printed row order: the raw first-station key (as printed)
    or the robust key. Each is a sign of a typo or of rows printed out of order. Checked per printed table (tidx)."""
    out = []
    groups = {}
    for p in P:
        groups.setdefault(_tkey(p), []).append(p)
    for k in sorted(groups):
        rows = sorted(groups[k], key=lambda p: p["row"])
        for a, b in zip(rows, rows[1:]):
            ra, rb = trip_key(a, off), trip_key(b, off)
            ka, kb = rkey[_rid(a)], rkey[_rid(b)]
            if rb < ra or kb < ka:
                out.append({"direction": k[0], "table": a.get("table") or "", "rows": [a["row"], b["row"]],
                            "keys_as_printed": [fmt_min(ra), fmt_min(rb)], "robust_keys": [fmt_min(ka), fmt_min(kb)]})
    return out


def owner_pairing(P, S, off, seqs=None, rkey=None):
    """Exact claims + neighbour pairing. Returns (claim: row-id -> trip_id, pair: row-id -> (trip_id, kind, delta),
    neighbours: set of row-ids). row-id = _rid(). kind is 'exact' or 'nearest'; delta = RailMe key - row key.
    seqs/rkey (from owner_sequences): the ordered row sequences and robust keys; without them, one sequence per
    printed table and the keys as printed (trip_key)."""
    if seqs is None:
        seqs = {}
        for p in P:
            seqs.setdefault(_tkey(p), []).append(p)
        seqs = {k: sorted(v, key=lambda p: p["row"]) for k, v in seqs.items()}
    key = (lambda p: rkey[_rid(p)]) if rkey is not None else (lambda p: trip_key(p, off))
    Sd = {d: sorted([s for s in S if s["direction"] == d], key=lambda s: (trip_key(s, off), s["trip_id"]))
          for d in ("westbound", "eastbound")}
    taken, claim = set(), {}
    for p in sorted(P, key=_rid):
        for s in Sd[p["direction"]]:
            if s["trip_id"] not in taken and _same_trip(p, s):
                taken.add(s["trip_id"])
                claim[_rid(p)] = s["trip_id"]
                break
    neighbours, cell = set(), {}
    for k in sorted(seqs):
        rows = seqs[k]
        mk = [marked(p) for p in rows]
        for i, p in enumerate(rows):
            if mk[i]:
                continue
            if (i > 0 and mk[i - 1]) or (i + 1 < len(rows) and mk[i + 1]):
                neighbours.add(_rid(p))
                cell[_rid(p)] = (key(p), None if i == 0 else key(rows[i - 1]),
                                 None if i + 1 == len(rows) else key(rows[i + 1]))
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
    r['publishes'] on every record and returns the decision. Published schedule = RailMe - DEL + ADD; an added row
    whose classify() partner is a deleted RailMe trip identical to it (within publish_tol) is left alone ('keep',
    same result). A direction without a table in the PDF is never touched. The builder publishes an alert only
    (no trip updates) when the result has merge_blocked=True (tables of one direction print different dates or
    weekdays, row ids occur twice, or a later table starts just after midnight) or order_uncertain=True (block
    boundaries uncertain; reasons in order_uncertain_why)."""
    present = sorted({p["direction"] for p in P})
    absent = [d for d in ("westbound", "eastbound") if d not in present]
    off = origin_offsets(P + S)
    off_pdf = origin_offsets(P)
    xtra = {}
    prow = printed_rows(parsed)   # printed order of tables the parser re-sorted
    seqs, rkey, fixes, tconf, tables = owner_sequences(P, off, off_pdf, xtra, prow)
    dropped = xtra["dropped"]   # rows dropped at a table join: exact and near repeats (one train printed twice)
    # the printed-order test of as_printed_slow_reading reads the direction's joined printed list where its tables
    # are merged (printed_order_list), as the reorder gate does
    order = {"blocked": {c["direction"] for c in tconf}, "dropped": set(dropped)}
    modes = table_modes(P)
    seq_modes = {}
    for k, rows in seqs.items():
        m = sum(1 for p in rows if marked(p))
        seq_modes[k] = "none" if m == 0 else "all" if m == len(rows) else "partial"
    any_mark = any(m != "none" for m in modes.values())
    full_row = any(p["highlighted"] for p in P)
    if not S:
        cls = "blanked_date"
    elif not any_mark:
        cls = "no_highlight"
    elif not full_row:
        cls = "cell_only_highlight"
    elif any(m == "partial" for m in seq_modes.values()):
        cls = "partial_band"
    else:
        cls = "whole_table"   # every direction with a mark is fully marked (a direction without one stays RailMe)
    res = {"scope": "owner", "class": cls, "table_modes": {"%s|%s" % k: v for k, v in modes.items()},
           "publish_tol": publish_tol, "present_directions": present, "absent_directions": absent}
    findings = []
    multi = {d: n for d, n in tables.items() if len(n) > 1}
    if multi:
        res["direction_tables"] = {d: list(n) for d, n in sorted(multi.items())}
        res["tables_merged"] = sorted(d for d in multi if not any(c["direction"] == d for c in tconf))
    if tconf:
        res["merge_blocked"] = True
        res["table_date_conflicts"] = tconf
        findings.append({"kind": "owner_direction_tables_dates_differ", "severity": "warning", "notify": True,
                         "summary": "tables of one direction print different dates or weekdays in their titles, so they "
                                    "were not merged into one timetable; alert only, no trip updates: %s" % "; ".join(
                                        "%s %r vs %r" % (c["direction"], c["tables"][0], c["tables"][1]) for c in tconf),
                         "action": "check which table belongs to the service date"})
    elif res.get("tables_merged"):
        findings.append({"kind": "owner_tables_merged", "severity": "info", "notify": False,
                         "summary": "%s printed as several tables; concatenated into one timetable per direction before "
                                    "forming blocks: %s" % (", ".join(res["tables_merged"]), "; ".join(
                                        "%s %s" % (d, n) for d, n in sorted(multi.items())))})
    if xtra["duplicate_ids"]:   # guard: two rows of one printed table with one row number (parser fault)
        res["merge_blocked"] = True
        res["duplicate_row_ids"] = [list(x[:3]) for x in xtra["duplicate_ids"]]
        findings.append({"kind": "owner_duplicate_row_ids", "severity": "warning", "notify": True,
                         "summary": "%d row id(s) occur twice within one printed table (%s): rows cannot be told "
                                    "apart; alert only, no trip updates" % (len(xtra["duplicate_ids"]), "; ".join(
                                        "%s %r row %s" % x[:3] for x in xtra["duplicate_ids"][:10])),
                         "action": "parser fault: check the parse of this PDF"})
    if xtra["repeats"]:
        hl = [x for x in xtra["repeats"] if x["kept"]["marked"] or x["dropped"]["marked"]]
        res["table_join_repeats"] = xtra["repeats"]
        findings.append({"kind": "owner_table_join_repeated_row", "severity": "warning" if hl else "info",
                         "notify": bool(hl),
                         "summary": "%d row(s) printed again in a later table of the same direction with identical "
                                    "times (one train, counted once%s): %s" % (
                                        len(xtra["repeats"]), "; %d of them highlighted" % len(hl) if hl else "",
                                        "; ".join("%s %s (%r row %s kept, %r row %s dropped)" % (
                                            x["direction"], x["times"], x["kept"]["table"], x["kept"]["row"],
                                            x["dropped"]["table"], x["dropped"]["row"]) for x in xtra["repeats"][:10])),
                         "action": "none needed unless the repeated train really runs twice"})
    if xtra["midnight"]:   # a table printed after midnight as 00:xx would land at the start of the day
        res["merge_blocked"] = True
        res["tables_after_midnight"] = xtra["midnight"]
        findings.append({"kind": "owner_table_after_midnight", "severity": "warning", "notify": True,
                         "summary": "a later table of one direction starts just after midnight (%s): its times are read "
                                    "as early morning of the service date, which is probably wrong; alert only, no "
                                    "trip updates" % "; ".join("%s %r ends %s, %r starts %s" % (
                                        x["direction"], x["tables"][0], x["first_table_ends"], x["tables"][1],
                                        x["next_table_starts"]) for x in xtra["midnight"]),
                         "action": "check the PDF: are those trains after midnight of the service date?"})
    why = []   # reasons for order_uncertain (alert only, no trip updates)
    if xtra["near_repeats"] or xtra["near_conflicts"]:   # one train printed at both sides of a table join
        nr = xtra["near_repeats"] + xtra["near_conflicts"]
        res["table_join_near_repeats"] = nr
        if xtra["near_conflicts"]:
            res["order_uncertain"] = True
            if any(x["resolution"] == "both_marked" for x in xtra["near_conflicts"]):
                why.append("two highlighted rows at a table join are one train printed twice with different times")
            if any(x["resolution"] == "key_corrected" for x in xtra["near_conflicts"]):
                why.append("a row at a table join is one train with the row next to it only after a first-station "
                           "key correction")

        def _nr(x):
            a_, b_ = x["rows"]
            return "%s %r row %s %s%s vs %r row %s %s%s (%s)" % (
                x["direction"], a_["table"], a_["row"], a_["times"], " highlighted" if a_["marked"] else "",
                b_["table"], b_["row"], b_["times"], " highlighted" if b_["marked"] else "", x["resolution"])
        findings.append({"kind": "owner_table_join_near_repeat", "severity": "warning", "notify": True,
                         "summary": "%d train(s) printed at both sides of a table join with different times (robust "
                                    "keys at most %d min apart): %s%s" % (
                                        len(nr), OWNER_NEAR_REPEAT_MIN, "; ".join(_nr(x) for x in nr[:10]),
                                        ("; both copies highlighted: alert only, no trip updates"
                                         if all(x["resolution"] == "both_marked" for x in xtra["near_conflicts"]) else
                                         "; one copy is near the other only after its first-station time was "
                                         "corrected (a typo, or a separate train slowed from its 2nd station): alert "
                                         "only, no trip updates")
                                        if xtra["near_conflicts"] else
                                        "; a highlighted copy is kept, the plain copy dropped"),
                         "action": "check PATCO's PDF: which copy is the train that runs?"})
    if xtra.get("join_close"):   # rows close together at a table join, one of them highlighted
        jc = xtra["join_close"]
        res["table_join_close_rows"] = jc
        findings.append({"kind": "owner_table_join_close_rows", "severity": "warning", "notify": True,
                         "summary": "%d pair(s) of rows %d-%d min apart at a table join, one of them highlighted: both "
                                    "are published as separate trains: %s" % (
                                        len(jc), OWNER_NEAR_REPEAT_MIN + 1, OWNER_JOIN_CLOSE_MIN, "; ".join(
                                            "%s %r row %s %s%s / %r row %s %s%s (%d min)" % (
                                                x["direction"], x["rows"][0]["table"], x["rows"][0]["row"],
                                                x["rows"][0]["times"], " highlighted" if x["rows"][0]["marked"] else "",
                                                x["rows"][1]["table"], x["rows"][1]["row"], x["rows"][1]["times"],
                                                " highlighted" if x["rows"][1]["marked"] else "", x["gap_min"])
                                            for x in jc[:10])),
                         "action": "check PATCO's PDF: if that is one train printed twice with different times, riders "
                                   "see an extra train"})
    for d in absent:   # (a direction absent on a normal date is only listed in absent_directions and the reasons)
        if not S and present:
            findings.append({"kind": "owner_direction_absent_blanked", "severity": "warning", "notify": True,
                             "summary": "RailMe has no train on this date and the PDF has no %s table: the PDF's %s "
                                        "trains are published, RailMe will show no %s train" % (d, ", ".join(present),
                                                                                             d),
                             "action": "check whether PATCO runs %s trains that day (another PDF?)" % d})
    if cls in OWNER_WHOLE_CLASSES:
        dele = {s["trip_id"] for s in S if s["direction"] in present}
        add = {_rid(p) for p in P if _rid(p) not in dropped}
        blocks = None
        pair, neighbours = {}, set()
    else:
        claim, pair, neighbours = owner_pairing(P, S, off, seqs, rkey)
        # A neighbour whose first-station key was corrected is a typo or a train really slowed from its 2nd station.
        # Pair it both ways: if the as-printed key keeps a different RailMe train (or none) than the corrected key,
        # the two readings publish different schedules. Order uncertain (alert only + notification) only when the
        # as-printed reading is possible (as_printed_slow_reading: later, in printed order, regular); otherwise the
        # row is a typo and the corrected key is used. This keeps first-cell typos of one or more headways (e.g. an
        # hour digit) and first cells later than their next stations published instead of alert only.
        fixed_nb = [x for x in sorted(neighbours) if x in fixes and x not in claim]
        if fixed_nb:
            byid = {_rid(p): p for p in P}
            rkey_raw = dict(rkey)
            for x in fixed_nb:
                rkey_raw[x] = trip_key(byid[x], off)
            _c2, pair_raw, _n2 = owner_pairing(P, S, off, seqs, rkey_raw)
            # The as-printed reading of one neighbour is paired with every OTHER row at its corrected key (one
            # neighbour at a time). With all corrected neighbours at their printed keys at once (pair_raw above), a
            # second neighbour's as-printed key could take the RailMe train this neighbour's as-printed key keeps; the
            # two readings of this row would then look equal and a possibly slowed train would be published as a typo.
            for x in fixed_nb:
                rk1 = dict(rkey)
                rk1[x] = trip_key(byid[x], off)
                _c3, pr1, _n3 = owner_pairing(P, S, off, seqs, rk1)
                if x in pr1:
                    pair_raw[x] = pr1[x]
                else:
                    pair_raw.pop(x, None)
            dual, typo = [], []
            for x in fixed_nb:
                a_, b_ = pair.get(x, (None,))[0], pair_raw.get(x, (None,))[0]
                if a_ == b_:
                    continue
                confirmed = _confirmed_by_railme(byid[x], fixes[x]["cell"], S)
                possible, ok = as_printed_slow_reading(byid[x], P, off, rkey, pair_raw.get(x), confirmed, prow,
                                                       order)
                lo, hi, pv, nx = printed_order_bounds(byid[x], P, off, rkey, prow, order)
                ent = dict(fixes[x], corrected_pairs=a_, as_printed_pairs=b_,
                           as_printed_delta_min=pair_raw[x][2] if x in pair_raw else None,
                           other_cells_one_railme_train=confirmed, as_printed_reading=ok,
                           printed_prev={"row": pv["row"], "key": fmt_min(lo)} if pv else None,
                           printed_next={"row": nx["row"], "key": fmt_min(hi)} if nx else None)
                (dual if possible else typo).append(ent)
            if typo:
                res["key_correction_read_as_typo"] = typo

                def _why(f):
                    w = f["as_printed_reading"]
                    out = []
                    if not w["later"]:
                        out.append("next stations imply an earlier departure")
                    if not w["in_order"]:
                        out.append("printed %s is outside the rows printed around it (%s .. %s)" % (
                            f["printed"], f["printed_prev"]["key"] if f["printed_prev"] else "table start",
                            f["printed_next"]["key"] if f["printed_next"] else "table end"))
                    if not w["regular"]:
                        out.append("no unclaimed RailMe train near %s" % f["raw_key"] if f["as_printed_pairs"] is None else
                                   "the RailMe train nearest %s is %+d min off" % (f["raw_key"],
                                                                                   f["as_printed_delta_min"]))
                    return ", ".join(out)
                findings.append({"kind": "owner_key_correction_read_as_typo", "severity": "info", "notify": False,
                                 "summary": "%d non-highlighted neighbour row(s) whose first-station time read as "
                                            "printed would keep a different RailMe train than the key their next "
                                            "stations imply, but cannot be a train slowed from its 2nd station; "
                                            "read as a typo: %s" % (len(typo), "; ".join(
                                                "%s row %s %s printed %s, next stations imply %s: keeps %s, not %s (%s)"
                                                % (f["direction"], f["row"], f["cell"], f["printed"], f["key"],
                                                   f["corrected_pairs"] or "none", f["as_printed_pairs"] or "none",
                                                   _why(f)) for f in typo[:10]))})
            if dual:
                res["order_uncertain"] = True
                res["key_correction_pairing_differs"] = dual
                why.append("a corrected neighbour key keeps a different RailMe train than the key as printed")
                findings.append({"kind": "owner_key_correction_pairing_differs", "severity": "warning",
                                 "notify": True,
                                 "summary": "%d non-highlighted neighbour row(s) have a first-station time that "
                                            "disagrees with their next stations; read as a typo they keep one RailMe "
                                            "train, read as printed (a train slowed from its 2nd station) another: "
                                            "alert only, no trip updates: %s" % (len(dual), "; ".join(
                                                "%s row %s %s printed %s, next stations imply %s: keeps %s vs %s" % (
                                                    f["direction"], f["row"], f["cell"], f["printed"], f["key"],
                                                    f["corrected_pairs"] or "none", f["as_printed_pairs"] or "none")
                                                for f in dual[:10])),
                                 "action": "check PATCO's PDF next to the highlighted block; a corrected PDF is "
                                           "picked up automatically"})
        protected = {v[0] for v in pair.values()}
        ties = []
        blocks = {"westbound": [], "eastbound": []}
        dele, add = set(), set()
        for (d, group) in sorted(seqs):
            rows = seqs[(d, group)]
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
                L = None if prv is None else rkey[_rid(prv)]
                R = None if nxt is None else rkey[_rid(nxt)]
                # A neighbour with exactly the key of the block row next to it, and which is not itself printed
                # exactly as a RailMe train (its pairing is 'nearest' or none), may be paired with the very train the
                # block row replaces (a typo in its first cells) or leave it outside the strict window. A neighbour
                # that is an exact RailMe twin is that train for certain (so an extra highlighted train in the same
                # minute as a regular one stays published).
                for x_, y_ in ((prv, rows[i]), (nxt, rows[j])):
                    if x_ is not None and rkey[_rid(x_)] == rkey[_rid(y_)] and \
                            (pair.get(_rid(x_)) or (None, None))[1] != "exact":
                        ties.append({"direction": d, "table": y_.get("table") or "", "block_row": y_["row"],
                                     "neighbour_row": x_["row"], "key": fmt_min(rkey[_rid(y_)]),
                                     "neighbour_paired": (pair.get(_rid(x_)) or (None, None))[1]})
                inside = [s for s in S if s["direction"] == d and (L is None or L < trip_key(s, off))
                          and (R is None or trip_key(s, off) < R)]
                kept = sorted(s["trip_id"] for s in inside if s["trip_id"] in protected)
                gone = sorted(s["trip_id"] for s in inside if s["trip_id"] not in protected)
                dele.update(gone)
                for p in rows[i:j + 1]:
                    add.add(_rid(p))

                def nb(x):
                    if x is None:
                        return None
                    pr = pair.get(_rid(x))
                    o = {"row": x["row"], "key": fmt_min(rkey[_rid(x)])}
                    if (x.get("table") or "") != (rows[i].get("table") or ""):
                        o["table"] = x.get("table") or ""
                    if _rid(x) in fixes:
                        o["key_as_printed"] = fixes[_rid(x)]["raw_key"]
                    if pr is None:
                        o.update(paired=None)
                    else:
                        o.update(paired=pr[0], kind=pr[1], delta_min=pr[2])
                    return o
                blk = rows[i:j + 1]
                gs = sorted((s for s in inside if s["trip_id"] not in protected), key=lambda s: (s["first"], s["trip_id"]))
                blocks[d].append({"table": rows[i].get("table") or "", "rows": [rows[i]["row"], rows[j]["row"]],
                                  "n_rows": j - i + 1,
                                  "first": fmt_min(min(p["first"] for p in blk)),
                                  "last": fmt_min(max(p["last"] for p in blk)),
                                  "_first": min(p["first"] for p in blk), "_last": max(p["last"] for p in blk),
                                  "_del_first": min((s["first"] for s in gs), default=None),
                                  "_del_last": max((s["last"] for s in gs), default=None),
                                  "_del_spans": [(s["first"], s["last"], s["trip_id"]) for s in gs],
                                  "window": [fmt_min(L) if L is not None else "service start",
                                             fmt_min(R) if R is not None else "service end"],
                                  "prev": nb(prv), "next": nb(nxt), "railme_deleted": len(gone),
                                  "railme_protected": kept})
                i = j + 1
        if ties:
            res["order_uncertain"] = True
            res["block_neighbour_ties"] = ties
            why.append("a non-highlighted neighbour row has the same key as the block row next to it")
            findings.append({"kind": "owner_block_neighbour_same_key", "severity": "warning", "notify": True,
                             "summary": "%d highlighted block edge(s) where the non-highlighted row next to it has the "
                                        "same first-station key and is not printed exactly as a RailMe train (typo in "
                                        "its first cells, or one train printed twice): "
                                        "%s; the block boundary is uncertain: alert only, no trip updates" % (
                                            len(ties), "; ".join("%s row %s next to block row %s, key %s" % (
                                                x["direction"], x["neighbour_row"], x["block_row"], x["key"])
                                                for x in ties[:10])),
                             "action": "check PATCO's PDF next to the highlighted block"})
    for r in recs:
        p, s = r["pdf"], r["static"]
        pa = p is not None and _rid(p) in add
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
    nonmono = nonmonotonic_keys(P, off, rkey)
    if fixes:
        res["key_corrections"] = [dict(fixes[x], neighbour=x in neighbours) for x in sorted(fixes)]
    # a published row (highlighted, or every row in the whole-PDF classes) whose first cell looks like a typo is
    # published as printed (owner decision) and always notified
    pub_fix = [fixes[x] for x in sorted(fixes) if x in add]
    if pub_fix:
        findings.append({"kind": "owner_published_row_key_corrected", "severity": "warning", "notify": True,
                         "summary": "%d published row(s) have a first-station time that disagrees with their next "
                                    "stations (typo?); published as printed: %s" % (len(pub_fix), "; ".join(
                                        "%s row %s %s printed %s, next stations imply %s" % (
                                            f["direction"], f["row"], f["cell"], f["printed"], f["key"])
                                        for f in pub_fix[:10])),
                         "action": "check PATCO's PDF; a corrected PDF is picked up automatically"})
    suspects = [first_cell_suspect(p, off_pdf) for p in sorted(P, key=_rid) if _rid(p) in add and _rid(p) not in fixes]
    suspects = [x for x in suspects if x]
    if suspects:
        res["first_cell_suspects"] = suspects
        findings.append({"kind": "owner_published_row_first_cell_suspect", "severity": "warning", "notify": True,
                         "summary": "%d published row(s) have a first-station time far from what their next two "
                                    "stations imply (a typo, or a train slowed from its 2nd station); published as "
                                    "printed: %s" % (len(suspects), "; ".join(
                                        "%s row %s %s printed %s, next stations imply %s" % (
                                            f["direction"], f["row"], f["cell"], f["printed"],
                                            ", ".join("%s %s" % kv for kv in sorted(f["implied_by"].items())))
                                        for f in suspects[:10])),
                         "action": "check PATCO's PDF; a corrected PDF is picked up automatically"})
    # Keys going backwards in a direction that has a highlighted block make the block's neighbours (and so the RailMe
    # trains it deletes) uncertain: no trip updates for that PDF, a whole-day alert, a notification. Only where the
    # ROBUST keys still go backwards between two rows neither of which had its key corrected: a one-cell typo that
    # robust_key corrects (also when the parser printed that row in its typo's place) leaves the order known and stays
    # published.
    marked_dirs = {p["direction"] for p in P if marked(p)}
    robust_back = set()
    by_table = {}
    for p in P:
        by_table.setdefault(_tkey(p), []).append(p)
    for k_, g_ in by_table.items():
        g_ = sorted(g_, key=lambda p: p["row"])
        if any(rkey[_rid(b)] < rkey[_rid(a)] and _rid(a) not in fixes and _rid(b) not in fixes
               for a, b in zip(g_, g_[1:])):
            robust_back.add(k_[0])
    uncertain = [x for x in nonmono if x["direction"] in marked_dirs and x["direction"] in robust_back] \
        if blocks is not None else []
    if uncertain:
        res["order_uncertain"] = True
        why.append("first-station keys go backwards in a direction with a highlighted block")
    # Reorder gate: a key correction that moves a row past the printed row next to it, while the row as printed was
    # in order, is either a typo printed in the right place or a train really slowed from its 2nd station (more than
    # the gap to the next train). The two readings give different blocks. Unless the row's other cells are one RailMe
    # train (then it is a typo of that train), the order is uncertain: alert only + notification.
    # Only rows that matter for a block: highlighted, a neighbour, or printed next to a highlighted row.
    # Printed order is the order on the PDF page (printed_rows), also where the parser re-sorted the table. Where the
    # tables of a direction are merged into one timetable, the rows are checked in ONE printed list (tables in printed
    # order, then printed row), so the last row of a table is compared with the first row of the next one (a row
    # slowed past a block that starts the next table). Tables that are not merged (titles print different dates) keep
    # one list each. Exact repeats at a join stay in the list (a row and its copy have the same keys, so a repeat
    # never passes its copy).
    reorder = []
    if blocks is not None:
        claimed = set(claim.values())   # RailMe trips printed exactly as a PDF row
        blocked_dirs = {c["direction"] for c in tconf}
        gate_lists = {}
        for k_, g_ in sorted(by_table.items()):
            g_ = sorted(g_, key=lambda p: _prow(p, prow))
            gk = (k_[0],) if k_[0] not in blocked_dirs else k_
            gate_lists.setdefault(gk, []).append((k_[1], g_))   # table index = printed table order
        gate_lists = {gk: [p for _t, g_ in sorted(v, key=lambda e: e[0]) for p in g_]
                      for gk, v in gate_lists.items()}
        for k_, g_ in sorted(gate_lists.items()):
            if k_[0] not in marked_dirs:
                continue
            for i_, p in enumerate(g_):
                x = _rid(p)
                if x not in fixes:
                    continue
                prev_, next_ = (g_[i_ - 1] if i_ > 0 else None), (g_[i_ + 1] if i_ + 1 < len(g_) else None)
                if not (marked(p) or x in neighbours or (prev_ is not None and marked(prev_))
                        or (next_ is not None and marked(next_))):
                    continue
                passes = []
                if prev_ is not None and trip_key(prev_, off) <= trip_key(p, off) and rkey[x] < rkey[_rid(prev_)]:
                    passes.append(prev_["row"])
                if next_ is not None and trip_key(p, off) <= trip_key(next_, off) and rkey[x] > rkey[_rid(next_)]:
                    passes.append(next_["row"])
                if not passes:
                    continue
                confirmed = _confirmed_by_railme(p, fixes[x]["cell"], S)
                slow = False
                if confirmed and not marked(p):
                    # The "typo of that RailMe train" exemption does not hold for a non-highlighted row that can be
                    # read as printed (as_printed_slow_reading; regular = an unclaimed RailMe train leaves exactly at
                    # the key as printed): a train slowed by exactly k headways from its 2nd station has its other
                    # cells equal the RailMe train k headways later
                    kr = trip_key(p, off)
                    at = next((s for s in sorted(S, key=lambda s: s["trip_id"]) if s["direction"] == p["direction"]
                               and s["trip_id"] not in claimed and trip_key(s, off) == kr), None)
                    slow = as_printed_slow_reading(p, P, off, rkey, None if at is None else (at["trip_id"], "key", 0),
                                                   True, prow, order)[0]
                if not confirmed or slow:
                    reorder.append(dict(fixes[x], passes_rows=passes, marked=marked(p),
                                        **({"other_cells_one_railme_train": True, "as_printed_reading_possible": True}
                                           if slow else {})))
    if reorder:
        res["order_uncertain"] = True
        res["key_correction_reorders"] = reorder
        why.append("a first-cell key correction moves a row past the printed row next to it")
        findings.append({"kind": "owner_key_correction_reorders", "severity": "warning", "notify": True,
                         "summary": "%d row(s) next to a highlighted block have a first-station time that disagrees "
                                    "with their next stations by more than the gap to the next train: a typo, or a "
                                    "train slowed from its 2nd station; the two readings give different blocks: "
                                    "alert only, no trip updates: %s" % (len(reorder), "; ".join(
                                        "%s row %s%s %s printed %s, next stations imply %s (passes row %s)" % (
                                            f["direction"], f["row"], " (highlighted)" if f["marked"] else "",
                                            f["cell"], f["printed"], f["key"],
                                            ", ".join(str(r_) for r_ in f["passes_rows"])) for f in reorder[:10])),
                         "action": "check PATCO's PDF: if the first-station time is a typo, a corrected PDF is picked "
                                   "up automatically; if the train really is slower from its 2nd station, the PDF is "
                                   "right and this date stays alert only"})
    if why:
        res["order_uncertain_why"] = why
    if nonmono:
        res["nonmonotonic_keys"] = nonmono
        findings.append({"kind": "owner_keys_nonmonotonic", "severity": "warning", "notify": True,
                         "summary": "first-station keys go backwards in printed row order in %d place(s) (typo or rows "
                                    "printed out of order); rows ordered by robust key: %s%s" % (len(nonmono), "; ".join(
                                        "%s %s rows %s keys %s robust %s" % (
                                            x["direction"], x["table"], x["rows"], "->".join(x["keys_as_printed"]),
                                            "->".join(x["robust_keys"])) for x in nonmono[:10]),
                                        "; the highlighted block boundaries are uncertain: alert only, no trip updates"
                                        if uncertain else ""),
                         # the PDF may be right (a train slowed from its 2nd station)
                         "action": "check PATCO's PDF: a typo (a corrected PDF is picked up automatically) or rows "
                                   "really printed that way (a train slowed right after its first station); see the "
                                   "other notifications for this PDF for what was published"})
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
        nfix = [fixes[x] for x in sorted(fixes) if x in neighbours]
        ofix = [fixes[x] for x in sorted(fixes) if x not in neighbours and x not in add]   # published rows: see above
        if nfix:
            findings.append({"kind": "owner_neighbour_key_corrected", "severity": "warning", "notify": True,
                             "summary": "%d non-highlighted neighbour row(s) have a first-station time that disagrees "
                                        "with their next stations (typo?); their key was taken from those stations "
                                        "for the window and the RailMe pairing (not published): %s" % (
                                            len(nfix), "; ".join("%s row %s %s printed %s, key %s (from %s)" % (
                                                f["direction"], f["row"], f["cell"], f["printed"], f["key"],
                                                ", ".join("%s %s" % kv for kv in sorted(f["implied_by"].items())))
                                                for f in nfix)),
                             "action": "check PATCO's PDF; a corrected PDF is picked up automatically"})
        if ofix:
            findings.append({"kind": "owner_row_key_corrected", "severity": "info", "notify": False,
                             "summary": "%d row(s) have a first-station time that disagrees with their next stations; "
                                        "used only to order the rows (not published): %s" % (
                                            len(ofix), "; ".join("%s row %s %s printed %s, key %s" % (
                                                f["direction"], f["row"], f["cell"], f["printed"], f["key"])
                                                for f in ofix[:10]))})
        if nearest:
            findings.append({"kind": "owner_neighbour_nearest", "severity": "info", "notify": False,
                             "summary": "%d non-highlighted neighbour row(s) differ from RailMe; each keeps its "
                                        "nearest RailMe train (not deleted): %s" % (len(nearest), "; ".join(
                                            "%s row %s -> %s (%+d min)" % (x[0], x[2], v[0], v[2]) for x, v in nearest))})
        if unpaired:
            findings.append({"kind": "owner_neighbour_unpaired", "severity": "warning", "notify": True,
                             "summary": "%d non-highlighted neighbour row(s) have no RailMe train in their cell; the "
                                        "row is not published and the RailMe trains inside the block window are "
                                        "replaced by the highlighted rows (this PDF: %d RailMe trains deleted, %d "
                                        "identical to a highlighted row left alone): %s"
                                        % (len(unpaired), n_del, res["left_alone"], "; ".join("%s row %s (key %s)" % (
                                            x[0], x[2], fmt_min(rkey[x])) for x in unpaired)),
                             "action": "check PATCO's PDF next to the highlighted block"})
        drift = [r for r in recs if not r["in_scope"] and r["direction"] in present
                 and (r["cls"] != "unchanged" or r["max_delta"] > publish_tol)
                 and not (r["pdf"] is not None and _rid(r["pdf"]) in dropped)]
        if drift:
            pr_ = sum(1 for r in drift if r["pdf"] is not None)
            so_ = sum(1 for r in drift if r["pdf"] is None)
            res["static_drift"] = {"pdf_rows_differ": pr_, "static_trips_without_row": so_,
                                   "outside_pdf_rows": sum(1 for p in P if _rid(p) not in add and _rid(p) not in dropped)}
            findings.append({"kind": "railme_static_drift", "severity": "info", "notify": False,
                             "summary": "%d non-highlighted PDF rows differ from RailMe static and %d RailMe trips have "
                                        "no PDF row, outside every block window (not published: RailMe static kept "
                                        "there)" % (pr_, so_)})
        else:
            res["static_drift"] = {"pdf_rows_differ": 0, "static_trips_without_row": 0,
                                   "outside_pdf_rows": sum(1 for p in P if _rid(p) not in add and _rid(p) not in dropped)}
    else:
        res["bands"] = None
        res["static_drift"] = None
    res["findings"] = findings
    return res


def owner_alert_coverage(windows, deleted, whole_day):
    """Alert-coverage invariant: every deleted RailMe trip must run at least partly inside an alert window of its
    direction (its [first departure, last arrival] intersects the window), unless the alert is whole-day. Returns the
    deleted trips that are not covered."""
    if whole_day:
        return []
    return [s for s in deleted if not any(a <= s["last"] and s["first"] <= z for a, z in windows.get(s["direction"], []))]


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
