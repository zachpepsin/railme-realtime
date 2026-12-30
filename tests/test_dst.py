#!/usr/bin/env python3
"""Printed PDF times on the days the clocks change (America/New_York), through patco_build_feed.py,
patco_validate_feed.py and patco_hourly.wording_check.

run:  python -I tests/test_dst.py        (writes under tests/_out/dst/)

A PDF prints clock times. GTFS counts a service day's times from noon minus 12 h, which is midnight except on the
days the clocks change: on Sunday 2026-11-01 (clocks go back at 2:00) it is 1:00 EDT, on Sunday 2027-03-14 (clocks go
forward at 2:00) it is 23:00 EST on the Saturday. Synthetic inputs built in code: a small RailMe-like static GTFS
folder and parse JSON in the shape parser v3 writes (tables without highlight, so their unmatched rows become NEW
trains). The builder and the validator run in child processes. Deterministic: --now is given.
What this proves, by check number:
  1  on ordinary days a printed time is midnight + minutes, as before (noon minus 12 h is midnight then), for every
     minute of the day and the night after it
  2  on the Saturdays before a change, times up to 23:59 are as before, and after midnight they are read on the
     Sunday's clock
  3  2026-11-01, one train's times (train_times): a train printed 1:40 .. 1:58, 1:02 .. 1:08 crossed the change; one
     printed 1:40 .. 1:58, 2:02 .. 2:08 ran in standard time; one printed only in 1:00-1:59 is read in daylight time;
     a typo going back a few minutes there stays as printed
  4  2027-03-14, one train's times: a train printed 1:50 .. 1:58, 3:00 .. 3:18 crossed the change; one printed 2:40 ..
     2:58, 3:00 .. 3:08 (a time that does not exist, then real ones) keeps its 28 minutes of running time; one printed
     2:10 .. 2:38 (only times that do not exist) is read an hour earlier too, so the two keep their order
  5  2026-11-01 build: a train printed 0:30 leaves at 0:30 EDT, before the service day of 11-01 begins, so it is on
     10-31 at 24:30:00 (GTFS times can't be negative); the trains of 3 have those times; one printed 2:30 leaves at
     2:30 EST; the whole-day alert starts at midnight; the validator finds no error and the round trip is OK
  6  a 2026-11-01 PDF whose only change is a train printed 0:30: the alert says the trip updates are in the file,
     and patco_hourly's wording check agrees (it takes a trip update's date from its entity id, not its start_date)
  7  2027-03-14 build: a train printed 0:30 leaves at 0:30 EST (01:30:00 of the service day); the trains of 4 have
     those times; one printed 3:30 leaves at 3:30 EDT; the validator finds no error, and the round trip differs only
     by the train printed 2:40 (a time that does not exist has no clock reading to compare: a note, as documented)
  8  an ordinary day, a row printed with a typo going backwards (22:00, 22:02, 21:53, ...): start_time is its first
     stop, 22:00:00, not its earliest time (the validator rejected that before), and it is published as printed
"""
import datetime as dt
import json
import os
import subprocess
import sys
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common  # noqa: E402  (puts patco/ on sys.path)
import patco_special_diff as D  # noqa: E402
import patco_build_feed as B  # noqa: E402
import patco_hourly as HR  # noqa: E402
from google.transit import gtfs_realtime_pb2 as rt  # noqa: E402

OUT = common.out_dir("dst")
TZ = ZoneInfo("America/New_York")
UTC = dt.timezone.utc
RUN = [0, 2, 3, 6, 8, 10, 12, 16, 18, 22, 24, 26, 27, 28]   # running minutes from the first station
WB = D.ORDER["westbound"]
FAIL = []
H = lambda h, m: h * 60 + m  # noqa: E731
PY = [sys.executable, "-I"]
VALIDATE = os.path.join(common.PATCO, "patco_validate_feed.py")
FALL, SPRING = dt.date(2026, 11, 1), dt.date(2027, 3, 14)


def check(name, cond, info=""):
    print("%-4s %s %s" % ("ok" if cond else "FAIL", name, info if not cond else ""))
    if not cond:
        FAIL.append(name)


def utc(y, mo, d, h, mi):
    return int(dt.datetime(y, mo, d, h, mi, tzinfo=UTC).timestamp())


def clock(ts):
    return [dt.datetime.fromtimestamp(x, TZ).strftime("%H:%M%Z") for x in ts]


def times_of(direction, t0, jump=0, cell=None):
    """{station: minutes as printed}; jump: minutes the clock moves at 2:00 (-60 when it goes back, +60 forward);
    cell=(station, minutes) overrides one printed time."""
    out = {}
    for i, st in enumerate(D.ORDER[direction]):
        t = t0 + RUN[i]
        out[st] = t + jump if jump and t >= H(2, 0) else t
    if cell:
        out[cell[0]] = cell[1]
    return out


def run_of(t0):
    """The real times of a westbound train leaving at POSIX t0, stop by stop."""
    return [t0 + r * 60 for r in RUN]


def train(date, t0, jump=0, cell=None):
    """train_times of a westbound train, in stop order."""
    tt = B.train_times(date, {"direction": "westbound", "times": times_of("westbound", t0, jump, cell)})
    return [tt[st] for st in WB]


def mk_parse(date, title, rows, flags=()):
    """Tables without highlight: westbound with rows [{station: minutes}], eastbound as RailMe (DAY)."""
    def trips(rows):
        return [{"row": i, "times": {st: "%02d:%02d" % (m // 60, m % 60) for st, m in r.items()},
                 "highlighted": False, "partial_highlight": False, "skipped": [], "missing": []}
                for i, r in enumerate(rows, 1)]
    return {"source_file": "synthetic.pdf", "title": "synthetic.pdf", "service_date": date.isoformat(),
            "confidence": "high", "agreement": {"agree": True, "disagreement_count": 0}, "human_check": False,
            "parse_flags": list(flags), "warnings": [], "legends": [],
            "directions": [{"direction": "westbound", "table": title, "trips": trips(rows)},
                           {"direction": "eastbound", "table": title,
                            "trips": trips([times_of("eastbound", t) for t in DAY])}]}


def mk_gtfs(name, t0s):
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
    trips = [("%s%04d" % (d[0].upper(), t), d) for d in ("westbound", "eastbound") for t in t0s]
    w("trips.txt", ["route_id", "service_id", "trip_id", "trip_headsign", "direction_id", "shape_id"],
      [["1", "ALL", tid, "x", 0 if d == "westbound" else 1, "SH_%s" % d[0]] for tid, d in trips])
    st_rows = []
    for tid, d in trips:
        for seq, (st, m) in enumerate(times_of(d, int(tid[1:])).items(), 1):
            hh = "%02d:%02d:00" % (m // 60, m % 60)
            st_rows.append([tid, hh, hh, sid[st], seq])
    w("stop_times.txt", ["trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence"], st_rows)
    return path


DAY = [H(6, 0) + 30 * k for k in range(21)]   # RailMe trains 6:00 .. 16:00, printed the same (the builder wants 20+)
G = mk_gtfs("gtfs", DAY)


def build(name, date, title, rows, now, flags=()):
    """Builder then validator on one PDF (rows plus the DAY trains); returns ({trip_id: NEW TripUpdate}, alerts feed,
    trip-updates feed, validator output), or (None, None, None, builder output) when the builder fails."""
    od = os.path.join(OUT, name)
    os.makedirs(od)
    pj = os.path.join(od, "in.parsed.json")
    json.dump(mk_parse(date, title, rows + [times_of("westbound", t) for t in DAY], flags), open(pj, "w"),
              indent=0, sort_keys=True)
    url = "https://www.ridepatco.org/schedules/%s.pdf" % date.isoformat()
    p = subprocess.run(PY + [common.BUILD_FEED, "--gtfs", G, "--static-version", "synthetic", "--feed-data-folder",
                             "synthetic", "--now", now, "--out-dir", od, "--policy", "owner", "--reflected-text",
                             "--item", "%s,%s,%s" % (date.isoformat(), url, pj)], capture_output=True, text=True)
    open(os.path.join(od, "build.log"), "w").write(p.stdout + p.stderr)
    if p.returncode != 0:
        return None, None, None, p.stdout + p.stderr
    tu, al = os.path.join(od, "patco_trip_updates.pb"), os.path.join(od, "patco_alerts.pb")
    feed = rt.FeedMessage.FromString(open(tu, "rb").read())
    alerts = rt.FeedMessage.FromString(open(al, "rb").read())
    v = subprocess.run(PY + [VALIDATE, "--gtfs", G, "--trip-updates", tu, "--alerts", al, "--parsed", pj, "--now", now,
                             "--printed-as-given", os.path.join(od, "printed_as_given.json")],
                       capture_output=True, text=True)
    open(os.path.join(od, "validate.log"), "w").write(v.stdout + v.stderr)
    new = {e.trip_update.trip.trip_id: e.trip_update for e in feed.entity
           if e.trip_update.trip.schedule_relationship == rt.TripDescriptor.NEW}
    return new, alerts, feed, v.stdout + v.stderr


def stop_times(tu):
    return [s.arrival.scheduled_time for s in tu.stop_time_update]


def descriptor(tu):
    return (tu.trip.start_date, tu.trip.start_time)


def round_trip_ok(vout):
    return "ERRORS: 0" in vout and "missing 0, extra 0 => OK" in vout


# ------------------------------------------------------------------ 1-2  ordinary days and the Saturdays before
bad = [(d, m) for d in (dt.date(2026, 12, 2), dt.date(2026, 7, 4)) for m in range(0, 1900)
       if B.posix(d, m) != B.service_base(d) + m * 60]
check("1  ordinary days: every printed minute 0:00 .. 31:39 is midnight + minutes, as before", not bad, bad[:5])
bad = [(d, m) for d in (dt.date(2026, 10, 31), dt.date(2027, 3, 13)) for m in range(0, 1440)
       if B.posix(d, m) != B.service_base(d) + m * 60]
check("2a the Saturdays before a change: 0:00 .. 23:59 as before", not bad, bad[:5])
check("2b ... after midnight the Sunday's clock: 10-31 26:30 is 2:30 EST, 3-13 27:30 is 3:30 EDT",
      B.posix(dt.date(2026, 10, 31), H(26, 30)) == utc(2026, 11, 1, 7, 30)
      and B.posix(dt.date(2027, 3, 13), H(27, 30)) == utc(2027, 3, 14, 7, 30))

# ------------------------------------------------------------------ 3  2026-11-01, one train's times
check("3a printed 1:40 .. 1:58, 1:02 .. 1:08: 1:40 EDT then 28 minutes forward, to 1:08 EST",
      train(FALL, H(1, 40), -60) == run_of(utc(2026, 11, 1, 5, 40)), clock(train(FALL, H(1, 40), -60)))
check("3b printed 1:40 .. 1:58, 2:02 .. 2:08: the standard-time train, 1:40 EST to 2:08 EST",
      train(FALL, H(1, 40)) == run_of(utc(2026, 11, 1, 6, 40)), clock(train(FALL, H(1, 40))))
check("3c printed 1:05 .. 1:33: daylight time (the clock before the change), 1:05 EDT to 1:33 EDT",
      train(FALL, H(1, 5)) == run_of(utc(2026, 11, 1, 5, 5)), clock(train(FALL, H(1, 5))))
typo = train(FALL, H(1, 20), cell=(WB[2], H(1, 13)))
check("3d a typo 1:20, 1:22, 1:13, 1:26 ..: as printed, all daylight time (not read as a crossing)",
      typo == [utc(2026, 11, 1, 5, 20) + m * 60 for m in [0, 2, -7] + RUN[3:]], clock(typo))

# ------------------------------------------------------------------ 4  2027-03-14, one train's times
check("4a printed 1:50 .. 1:58, 3:00 .. 3:18: 1:50 EST then 28 minutes forward, to 3:18 EDT",
      train(SPRING, H(1, 50), 60) == run_of(utc(2027, 3, 14, 6, 50)), clock(train(SPRING, H(1, 50), 60)))
check("4b printed 2:40 .. 2:58, 3:00 .. 3:08 (2:40 does not exist): 28 minutes of running time, to 3:08 EDT",
      train(SPRING, H(2, 40)) == run_of(utc(2027, 3, 14, 6, 40)), clock(train(SPRING, H(2, 40))))
check("4c printed 2:10 .. 2:38 (none exists): an hour earlier as well, 1:10 EST to 1:38 EST, before the 4b train",
      train(SPRING, H(2, 10)) == run_of(utc(2027, 3, 14, 6, 10)), clock(train(SPRING, H(2, 10))))

# ------------------------------------------------------------------ 5  2026-11-01 build
new, alerts, feed, vout = build("fall_back", FALL, "SUNDAY, 11/1",
                                [times_of("westbound", H(0, 30)), times_of("westbound", H(1, 40), -60),
                                 times_of("westbound", H(1, 40)), times_of("westbound", H(2, 30))],
                                "2026-10-31T12:00")
ids = ["PATCO_SPECIAL_20261101_W_%s" % x for x in ("0030", "0102", "0140", "0230")]
check("5a builder ran; the four night rows are NEW (the day trains match RailMe)",
      new is not None and sorted(new) == ids, vout if new is None else sorted(new))
if new is not None:
    t = new[ids[0]]
    check("5b printed 0:30 leaves at 0:30 EDT (04:30 UTC), an hour before the service day of 11-01 begins",
          stop_times(t)[0] == utc(2026, 11, 1, 4, 30) and B.service_base(FALL) == utc(2026, 11, 1, 5, 0),
          stop_times(t)[0])
    check("5c ... so it is on the service day of 10-31, at 24:30:00", descriptor(t) == ("20261031", "24:30:00"),
          descriptor(t))
    check("5d the crossing train: as 3a, 00:40:00 of the service day",
          stop_times(new[ids[1]]) == run_of(utc(2026, 11, 1, 5, 40))
          and descriptor(new[ids[1]]) == ("20261101", "00:40:00"), clock(stop_times(new[ids[1]])))
    check("5e the standard-time train: as 3b, 01:40:00 of the service day",
          stop_times(new[ids[2]]) == run_of(utc(2026, 11, 1, 6, 40))
          and descriptor(new[ids[2]]) == ("20261101", "01:40:00"), clock(stop_times(new[ids[2]])))
    t = new[ids[3]]
    check("5f printed 2:30 leaves at 2:30 EST (07:30 UTC), 02:30:00 of the service day",
          stop_times(t)[0] == utc(2026, 11, 1, 7, 30) and descriptor(t) == ("20261101", "02:30:00"), descriptor(t))
    imp = [(p.start, p.end) for e in alerts.entity for p in e.alert.impact_period]
    check("5g the whole-day alert starts at midnight EDT (04:00 UTC), before the 0:30 train",
          len(imp) == 1 and imp[0][0] == utc(2026, 11, 1, 4, 0), imp)
    check("5h validator: no error, round trip OK (the 0:30 train counts for 11-01)", round_trip_ok(vout), vout[-800:])

# ------------------------------------------------------------------ 6  the wording check
new, alerts, feed, vout = build("fall_back_only_0030", FALL, "SUNDAY, 11/1", [times_of("westbound", H(0, 30))],
                                "2026-10-31T12:00")
check("6a builder ran; one NEW train, on 10-31", new is not None and len(feed.entity) == 1
      and [descriptor(t) for t in new.values()] == [("20261031", "24:30:00")], vout if new is None else new.keys())
if new is not None:
    probs, per = HR.wording_check(alerts, feed)
    check("6b the alert's wording says the trip updates are in the file, and the wording check agrees",
          not probs and [x["wording"] for x in per] == ["reflected"] and per[0]["trip_updates_for_date"], (probs, per))
    check("6c validator: no error, round trip OK", round_trip_ok(vout), vout[-800:])

# ------------------------------------------------------------------ 7  2027-03-14 build
new, alerts, feed, vout = build("spring_forward", SPRING, "SUNDAY, 3/14",
                                [times_of("westbound", H(0, 30)), times_of("westbound", H(1, 50), 60),
                                 times_of("westbound", H(2, 40)), times_of("westbound", H(3, 30))],
                                "2027-03-13T12:00")
ids = ["PATCO_SPECIAL_20270314_W_%s" % x for x in ("0030", "0150", "0240", "0330")]
check("7a builder ran; the four night rows are NEW", new is not None and sorted(new) == ids,
      vout if new is None else sorted(new))
if new is not None:
    t = new[ids[0]]
    check("7b printed 0:30 leaves at 0:30 EST (05:30 UTC); the service day began at 23:00 EST, so 01:30:00",
          stop_times(t)[0] == utc(2027, 3, 14, 5, 30) and descriptor(t) == ("20270314", "01:30:00"), descriptor(t))
    check("7c the crossing train and the one printed from 2:40: as 4a and 4b",
          stop_times(new[ids[1]]) == run_of(utc(2027, 3, 14, 6, 50))
          and stop_times(new[ids[2]]) == run_of(utc(2027, 3, 14, 6, 40))
          and descriptor(new[ids[2]]) == ("20270314", "02:40:00"), clock(stop_times(new[ids[2]])))
    t = new[ids[3]]
    check("7d printed 3:30 leaves at 3:30 EDT (07:30 UTC), 03:30:00 of the service day",
          stop_times(t)[0] == utc(2027, 3, 14, 7, 30) and descriptor(t) == ("20270314", "03:30:00"), descriptor(t))
    rt_ = [ln.split() for ln in vout.splitlines() if ln.startswith(("round trip", "   missing", "   extra"))]
    check("7e validator: no error; the round trip differs only by the train printed 2:40 (read as 1:40)",
          "ERRORS: 0" in vout and len(rt_) == 3 and rt_[0][-6:] == ["missing", "1,", "extra", "1", "=>", "MISMATCH"]
          and rt_[1:] == [["missing", "westbound", "first=02:40"], ["extra", "westbound", "first=01:40"]], rt_)

# ------------------------------------------------------------------ 8  an ordinary day, a typo row
ORD = dt.date(2026, 12, 2)
flag = {"kind": "nonmonotonic_trip", "direction": "westbound", "table": "WEDNESDAY, 12/2", "row": 1, "notify": True}
new, alerts, feed, vout = build("typo_ordinary", ORD, "WEDNESDAY, 12/2",
                                [times_of("westbound", H(22, 0), cell=(WB[2], H(21, 53)))], "2026-12-01T12:00",
                                flags=[flag])
check("8a builder ran; the typo row is NEW", new is not None and len(new) == 1, vout if new is None else new.keys())
if new is not None:
    t = list(new.values())[0]
    check("8b start_time is the first stop, 22:00:00; the times are as printed (21:53 third)",
          descriptor(t) == ("20261202", "22:00:00")
          and stop_times(t) == [B.posix(ORD, H(22, 0) + m) for m in [0, 2, -7] + RUN[3:]],
          (descriptor(t), clock(stop_times(t))))
    check("8c validator: no error (times decrease is a note for a row printed so), round trip OK",
          round_trip_ok(vout) and "printed as given" in vout, vout[-800:])

print("FAILED: %s" % FAIL if FAIL else "ALL OK")
sys.exit(1 if FAIL else 0)
