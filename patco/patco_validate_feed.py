#!/usr/bin/env python3
"""Read generated GTFS-Realtime .pb files back with gtfs_realtime_pb2, print them as text, and check them.

Usage: python -I patco_validate_feed.py --gtfs GTFS_DIR [--alerts A.pb] [--trip-updates T.pb]
                                         [--now YYYY-MM-DDTHH:MM:SS] [--grace-min 60] [--printed-as-given PAG.json]
                                         [--parsed PARSED.json ...] [--expected EXPECTED.json ...]
                                         [--print-entities N] [--text-out DIR]

patco_hourly.py runs it on each part (alerts, trip updates) and again on the two parts split back out of the
published realtime.pb. GTFS_DIR is the RailMe static GTFS folder. Exit 0 when there is no error, 1 otherwise. The
output ends with "ERRORS: <n>" and at most 50 error lines; patco_hourly.py reads that block (a trip-update error
starts with "tu <entity id>: ").

Checks (each failure is an error):
  * header: gtfs_realtime_version 2.0, FULL_DATASET, timestamp set; unique entity ids; exactly one payload per
    entity, and no is_deleted;
  * alerts: header, description and url present; at least one informed_entity; direction_id only with route_id;
    known route; impact_period end after start, and inside a communication_period when there is one;
  * every trip update: a start_date of 8 characters (YYYYMMDD), the date its entity id names (PATCO_YYYYMMDD_...,
    PATCO_SPECIAL_YYYYMMDD_...: the special's date), except for a NEW train with a stop before that date's service day
    begins (before 1:00 on the Sunday the clocks go back), which is on the day before;
  * DELETED / CANCELED: the trip exists in the GTFS and its service runs on start_date; no stop_time_updates;
  * NEW: trip_id not used in the GTFS, known route, stop_sequence strictly increasing, known stops, every stop NO_DATA
    with arrival and departure scheduled_time present and no time, delay or uncertainty (the PDF has no predictions),
    start_time == first departure, times not decreasing and inside the service day (up to +30 h). A trip listed in
    --printed-as-given (the builder's printed_as_given.json: PDF rows whose printed times go backwards) gets a note
    instead of a "times decrease" error;
  * SCHEDULED: the trip exists in the GTFS. Any other schedule_relationship is an error.
Round trip (--parsed): static trips on the date - DELETED/CANCELED + NEW (+ SCHEDULED retimes) must equal the PDF
timetable exactly. With --now, trips whose latest time (any stop, at its latest reading) + --grace-min is before --now
are not compared, because the builder drops finished trips. The round-trip result (OK or MISMATCH) is printed as a
note; it is not an error.
Trip updates are compared under the date their entity id names, with times as the PDF prints them (New York clock).
A time printed in the hour the clocks skip (2:00-2:59 when they go forward) has no clock reading of its own, so a
train printed with one is reported missing and, read an hour earlier or later (as the builder's train_times reads
it), extra.
Round trip (--expected FILE): the same, against an explicit expected timetable instead of a parse, e.g. for the
builder's --scope highlight with a pdf_base_mismatch (static outside the bands + PDF inside). FILE: {"service_date",
"label", "trips": [{direction, times: {station: "HH:MM"}}]}; "trips": null means "no TripUpdates expected for this
date".
"""
import argparse
import datetime as dt
import json
import os
import re
import sys
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import patco_special_diff as D  # noqa: E402
from google.protobuf import text_format  # noqa: E402
from google.transit import gtfs_realtime_pb2 as rt  # noqa: E402

TZ = ZoneInfo("America/New_York")


def base_of(ymd):
    d = dt.date(int(ymd[:4]), int(ymd[4:6]), int(ymd[6:]))
    return int(dt.datetime(d.year, d.month, d.day, 12, tzinfo=TZ).timestamp()) - 43200, d


def latest_posix(date, minutes):
    """The latest POSIX time `minutes` after midnight of `date` can be on a New York clock (a time as the PDF prints
    it; its two readings differ only in the hour the clocks change). The builder's expired() keeps a trip at least
    until the latest of these over its stops + its grace."""
    clock = dt.datetime(date.year, date.month, date.day) + dt.timedelta(minutes=minutes)
    return max(int(clock.replace(tzinfo=TZ, fold=f).timestamp()) for f in (0, 1))


def clock_min(posix, date):
    """Minutes after midnight of `date` on a New York clock at `posix`: the time as the PDF prints it."""
    clock = dt.datetime.fromtimestamp(posix, TZ).replace(tzinfo=None)
    return int((clock - dt.datetime(date.year, date.month, date.day)).total_seconds()) // 60


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--alerts")
    ap.add_argument("--trip-updates")
    ap.add_argument("--gtfs", required=True)
    ap.add_argument("--parsed", nargs="*", default=[])
    ap.add_argument("--expected", nargs="*", default=[])
    ap.add_argument("--print-entities", type=int, default=3)
    ap.add_argument("--text-out")
    ap.add_argument("--now", help="local build time used for the feed (round trip ignores trips finished before it)")
    ap.add_argument("--grace-min", type=int, default=60, help="builder keeps a trip until last arrival + this")
    ap.add_argument("--printed-as-given", help="builder's printed_as_given.json: NEW trips whose PDF row prints times "
                                               "going backwards; for these 'times decrease' is a note, not an error")
    a = ap.parse_args()
    pag = set(json.load(open(a.printed_as_given))["trip_ids"]) if a.printed_as_given else set()
    now_ts = int(dt.datetime.fromisoformat(a.now).replace(tzinfo=TZ).timestamp()) if a.now else None
    g = D.Gtfs(a.gtfs)
    errors, notes = [], []
    notes_seen = set()

    def err(m):
        errors.append(m)

    feeds = {}
    for name, path in (("alerts", a.alerts), ("trip_updates", a.trip_updates)):
        if not path:
            continue
        data = open(path, "rb").read()
        f = rt.FeedMessage.FromString(data)
        feeds[name] = f
        txt = text_format.MessageToString(f)
        if a.text_out:
            with open(os.path.join(a.text_out, os.path.basename(path) + ".parsed.txt"), "w") as fo:
                fo.write(txt)
        print("=" * 30, name, path, "%d bytes, %d entities" % (len(data), len(f.entity)))
        print(text_format.MessageToString(f.header))
        for e in f.entity[: a.print_entities if name == "trip_updates" else len(f.entity)]:
            print(text_format.MessageToString(e, as_one_line=(name == "trip_updates")))
        if name == "trip_updates" and len(f.entity) > a.print_entities:
            print("... (%d more entities; full text in *.parsed.txt)" % (len(f.entity) - a.print_entities))
        h = f.header
        if h.gtfs_realtime_version != "2.0":
            err("%s: gtfs_realtime_version %r" % (name, h.gtfs_realtime_version))
        if h.incrementality != rt.FeedHeader.FULL_DATASET:
            err("%s: not FULL_DATASET" % name)
        if not h.timestamp:
            err("%s: header.timestamp missing" % name)
        ids = [e.id for e in f.entity]
        if len(ids) != len(set(ids)):
            err("%s: duplicate entity ids" % name)
        for e in f.entity:
            kinds = [k for k in ("trip_update", "vehicle", "alert") if e.HasField(k)]
            if len(kinds) != 1 or e.is_deleted:
                err("%s %s: payload %s is_deleted=%s" % (name, e.id, kinds, e.is_deleted))

    # ---------------------------------------------------------------- alerts
    for e in feeds.get("alerts", rt.FeedMessage()).entity:
        al = e.alert
        if not al.header_text.translation or not al.description_text.translation:
            err("alert %s: header/description missing" % e.id)
        if not al.url.translation:
            err("alert %s: url missing" % e.id)
        if not al.informed_entity:
            err("alert %s: no informed_entity" % e.id)
        for ie in al.informed_entity:
            if ie.HasField("direction_id") and not ie.HasField("route_id"):
                err("alert %s: direction_id without route_id" % e.id)
            if ie.HasField("route_id") and ie.route_id not in g.routes:
                err("alert %s: unknown route %s" % (e.id, ie.route_id))
        for ip in al.impact_period:
            if ip.end <= ip.start:
                err("alert %s: impact end<=start" % e.id)
            if al.communication_period and not any((not c.HasField("start") or c.start <= ip.start) and
                                                   (not c.HasField("end") or ip.end <= c.end)
                                                   for c in al.communication_period):
                err("alert %s: impact_period not inside communication_period" % e.id)
        notes.append("alert %s: comm=%s impact=%s ie=%s" % (
            e.id, [(dt.datetime.fromtimestamp(c.start, TZ).strftime("%m-%d %H:%M") if c.HasField("start") else "-",
                    dt.datetime.fromtimestamp(c.end, TZ).strftime("%m-%d %H:%M")) for c in al.communication_period],
            [(dt.datetime.fromtimestamp(p.start, TZ).strftime("%m-%d %H:%M"),
              dt.datetime.fromtimestamp(p.end, TZ).strftime("%m-%d %H:%M")) for p in al.impact_period],
            [text_format.MessageToString(ie, as_one_line=True) for ie in al.informed_entity]))

    # ---------------------------------------------------------------- trip updates
    per_date = {}
    for e in feeds.get("trip_updates", rt.FeedMessage()).entity:
        tu = e.trip_update
        td = tu.trip
        rel = td.schedule_relationship
        if len(td.start_date) != 8:
            err("tu %s: start_date %r" % (e.id, td.start_date))
            continue
        base, date = base_of(td.start_date)
        m = re.match(r"PATCO_(?:SPECIAL_)?(\d{8})_", e.id)
        ymd = m.group(1) if m else td.start_date   # the special's date
        pbase, pdate = base_of(ymd)
        earliest = min((s.departure.scheduled_time for s in tu.stop_time_update), default=None)
        if td.start_date != ymd and not (rel == rt.TripDescriptor.NEW and earliest is not None and earliest < pbase
                                         and date == pdate - dt.timedelta(days=1)):
            err("tu %s: start_date %s, but the entity id names %s" % (e.id, td.start_date, ymd))
        bucket = per_date.setdefault(ymd, {"removed": set(), "new": [], "scheduled": {}})
        if rel in (rt.TripDescriptor.DELETED, rt.TripDescriptor.CANCELED):
            t = g.trips.get(td.trip_id)
            if t is None:
                err("tu %s: removed trip %s not in GTFS" % (e.id, td.trip_id))
            elif t["service_id"] not in g.active_services(date):
                err("tu %s: trip %s service %s not active on %s" % (e.id, td.trip_id, t["service_id"], date))
            if tu.stop_time_update:
                err("tu %s: removed trip with stop_time_updates" % e.id)
            bucket["removed"].add(td.trip_id)
        elif rel == rt.TripDescriptor.NEW:
            if td.trip_id in g.trips:
                err("tu %s: NEW trip_id %s exists in GTFS" % (e.id, td.trip_id))
            if td.route_id not in g.routes:
                err("tu %s: NEW route_id %r unknown" % (e.id, td.route_id))
            seqs = [s.stop_sequence for s in tu.stop_time_update]
            if seqs != sorted(set(seqs)):
                err("tu %s: stop_sequence not strictly increasing" % e.id)
            last = None
            times = {}
            for s in tu.stop_time_update:
                if s.stop_id not in g.stops:
                    err("tu %s: unknown stop %s" % (e.id, s.stop_id))
                if s.schedule_relationship != rt.TripUpdate.StopTimeUpdate.NO_DATA:
                    err("tu %s: NEW stop not NO_DATA" % e.id)
                if not (s.HasField("arrival") and s.HasField("departure") and s.arrival.HasField("scheduled_time")
                        and s.departure.HasField("scheduled_time")):
                    err("tu %s: NEW stop without arrival/departure scheduled_time" % e.id)
                    continue
                if any(ev.HasField(f) for ev in (s.arrival, s.departure) for f in ("time", "delay", "uncertainty")):
                    err("tu %s: NO_DATA stop with a prediction (time, delay or uncertainty)" % e.id)
                for v in (s.arrival.scheduled_time, s.departure.scheduled_time):
                    if last is not None and v < last:
                        if td.trip_id in pag:
                            if ("pag", e.id) not in notes_seen:
                                notes_seen.add(("pag", e.id))
                                notes.append("printed as given: tu %s times decrease (PATCO's PDF prints this row so; "
                                             "parse_flags nonmonotonic_trip)" % e.id)
                        else:
                            err("tu %s: times decrease" % e.id)
                    last = v
                    if not (base <= v <= base + 30 * 3600):
                        err("tu %s: time %d outside service day" % (e.id, v))
                times[g.station_of[s.stop_id]] = clock_min(s.arrival.scheduled_time, pdate)
            if tu.stop_time_update:
                first = tu.stop_time_update[0].departure.scheduled_time - base
                if td.start_time and D.hms_to_sec(td.start_time) != first:
                    err("tu %s: start_time %s != first departure" % (e.id, td.start_time))
            dirn = "westbound" if td.direction_id == 0 else "eastbound"
            bucket["new"].append({"direction": dirn, "times": times})
        elif rel == rt.TripDescriptor.SCHEDULED:
            t = g.trips.get(td.trip_id)
            if t is None:
                err("tu %s: SCHEDULED trip %s not in GTFS" % (e.id, td.trip_id))
                continue
            times = {}
            for s in tu.stop_time_update:
                if s.schedule_relationship == rt.TripUpdate.StopTimeUpdate.SKIPPED:
                    continue
                times[g.station_of[s.stop_id]] = clock_min(s.arrival.time, pdate)
            bucket["scheduled"][td.trip_id] = times
        else:
            err("tu %s: unexpected schedule_relationship %s" % (e.id, rel))

    # ---------------------------------------------------------------- round trip vs PDF
    jobs = [(pj, None) for pj in a.parsed] + [(None, ej) for ej in a.expected]
    for pj, ej in jobs:
        if ej is not None:
            E = json.load(open(ej))
            parsed = {"service_date": E["service_date"]}
            pj = E.get("label") or ej
            ymd = E["service_date"].replace("-", "")
            if E["trips"] is None:
                n = len(per_date.get(ymd, {}).get("removed", ())) + len(per_date.get(ymd, {}).get("new", ()))
                notes.append("round trip %s (%s): no TripUpdates expected; found %d => %s" %
                             (os.path.basename(pj), ymd, n, "OK" if n == 0 else "MISMATCH"))
                continue
        else:
            parsed = json.load(open(pj))
            E = None
        ymd = parsed["service_date"].replace("-", "")
        date = dt.date.fromisoformat(parsed["service_date"])
        bucket = per_date.get(ymd)
        if bucket is None:
            notes.append("round trip %s: no TripUpdates for %s in feed (alert-only, expired or beyond horizon)" %
                         (os.path.basename(pj), ymd))
            continue
        S = D.static_trips(g, g.active_services(date))
        eff = []
        for s in S:
            if s["trip_id"] in bucket["removed"]:
                continue
            if s["trip_id"] in bucket["scheduled"]:
                eff.append((s["direction"], tuple(sorted(bucket["scheduled"][s["trip_id"]].items()))))
            else:
                eff.append((s["direction"], tuple(sorted(s["times"].items()))))
        eff += [(n["direction"], tuple(sorted(n["times"].items()))) for n in bucket["new"]]
        if E is not None:
            P = [{"direction": t["direction"], "times": {k: D._hm(v) for k, v in t["times"].items()}} for t in E["trips"]]
        else:
            P = D.pdf_trips(parsed)
        want = [(p["direction"], tuple(sorted(p["times"].items()))) for p in P]
        have = list(eff)
        n_fin = 0
        if now_ts is not None:
            live = lambda t: max(latest_posix(date, v) for _, v in t[1]) + 60 * a.grace_min >= now_ts  # noqa: E731
            n_fin = sum(1 for t in want if not live(t))
            want, have = [t for t in want if live(t)], [t for t in have if live(t)]
        want, have = sorted(want), sorted(have)
        # trips already finished may have been dropped from the feed: compare only the unexpired part
        from collections import Counter
        cw, ch = Counter(want), Counter(have)
        missing = cw - ch
        extra = ch - cw
        status = "OK" if not missing and not extra else "MISMATCH"
        notes.append("round trip %s (%s): PDF %d trips, static %d, -removed %d, +new %d, scheduled %d -> "
                     "effective %d; missing %d, extra %d => %s" % (
                         os.path.basename(pj), ymd, len(P), len(S), len(bucket["removed"]), len(bucket["new"]),
                         len(bucket["scheduled"]), len(have), sum(missing.values()), sum(extra.values()), status)
                     + (" (%d PDF trips already finished at --now, not compared)" % n_fin if n_fin else ""))
        if status != "OK":
            for k in list(missing)[:3]:
                notes.append("   missing %s first=%s" % (k[0], D.fmt_min(min(v for _, v in k[1]))))
            for k in list(extra)[:3]:
                notes.append("   extra   %s first=%s" % (k[0], D.fmt_min(min(v for _, v in k[1]))))
    print("=" * 30, "checks")
    for n in notes:
        print(n)
    print("ERRORS:", len(errors))
    for e in errors[:50]:
        print("  ", e)
    sys.exit(1 if errors else 0)


if __name__ == "__main__":
    main()
