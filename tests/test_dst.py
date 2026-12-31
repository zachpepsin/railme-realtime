#!/usr/bin/env python3
"""Printed PDF times on the days the clocks change (America/New_York), through patco_build_feed.py,
patco_validate_feed.py and patco_hourly.wording_check.

run:  python -I tests/test_dst.py        (writes under tests/_out/dst/)

A PDF prints clock times. GTFS counts a service day's times from noon minus 12 h, which is midnight except on the
days the clocks change: on Sunday 2026-11-01 (clocks go back at 2:00) it is 1:00 EDT, on Sunday 2027-03-14 (clocks go
forward at 2:00) it is 23:00 EST on the Saturday. Synthetic inputs built in code: small RailMe-like static GTFS
folders and parse JSON in the shape parser v3 writes. The builder and the validator run in child processes.
Deterministic: --now is given.
What this proves, by check number:
  1  on ordinary days a printed time is midnight + minutes, as before (noon minus 12 h is midnight then), for every
     minute of the day and the night after it
  2  on the Saturdays before a change, times up to 23:59 are as before, and after midnight they are read on the
     Sunday's clock
  3  2026-11-01, one train's times (train_times): a train printed 1:40 .. 1:58, 1:02 .. 1:08 crossed the change; one
     printed 1:40 .. 1:58, 2:02 .. 2:08 ran in standard time; one printed only in 1:00-1:59 is read in daylight time;
     a typo going back a few minutes there stays as printed
  4  2027-03-14, one train's times: a train printed 1:50 .. 1:58, 3:00 .. 3:18 crossed the change; one printed 2:40 ..
     2:58, 3:02 .. 3:08 (times that do not exist, then real ones) keeps its 28 minutes of running time; one printed
     2:10 .. 2:38 (only times that do not exist) is read an hour earlier too, so the two keep their order
  5  2026-11-01 build (no highlight): a train printed 0:30 leaves at 0:30 EDT, before the service day of 11-01
     begins, so it is on 10-31 at 24:30:00 (GTFS times can't be negative); one printed 1:00 is the first of 11-01's
     service day; the 3a and 3b trains have those times; one printed 2:30 leaves at 2:30 EST; the whole-day alert
     starts at midnight; the validator finds no error, the round trip is OK, and a wrong start_date is an error
  6  a 2026-11-01 PDF whose only change is a train printed 0:30: the alert says the trip updates are in the file,
     and patco_hourly's wording check agrees (it takes a trip update's date from its entity id, not its start_date)
  7  2026-11-01 at 1:59 EDT, --expire trip --lead-hours 0: the 0:30 train is kept (until 1:58 standard time: 60 min
     after its last time, 0:58, at its latest reading), and the alert starts at midnight; no validator error
  8  2027-03-14 build (no highlight): a train printed 0:30 leaves at 0:30 EST (01:30:00 of the service day); the 4a
     and 4b trains have those times; one printed 3:30 leaves at 3:30 EDT; the validator finds no error, and the round
     trip differs only by the 4b train (a time that does not exist has no clock reading to compare: a note, as
     documented)
  9  alert windows (posix_window) cover every clock reading of the times in them; 2027-03-14 build with a highlighted row
     in the skipped hour (RailMe's 2:00 westbound printed 2:05) and one after it (RailMe's 2:34 eastbound printed
     3:02): both are replaced, every added stop is inside an impact period, and the validator finds no error (every
     impact period inside the communication period, which ends with the 2:05 train's window, at 3:33 EDT); the
     RailMe trains it deletes run at least partly inside an impact period
  10 SCHEDULED retimes (--policy v3i --retimed-as scheduled; the hourly job never uses it) of RailMe's 1:00 and 1:40
     trains on 2026-11-01, printed 1:02 .. 1:30 and 1:42 .. 1:58, 2:00, 2:04 .. 2:10: each read as a whole, in daylight
     and in standard time; the round trip is OK
  11 a row printed with a typo going backwards: on an ordinary day (22:00, 22:02, 21:53, ...) start_time is its first
     stop, 22:00:00, not its earliest time (the validator rejected that before), and it is published as printed; on
     2026-11-01 (1:05, 1:07, 0:58, ...) its 0:58 stop is before the service day of 11-01, so it is on 10-31, 25:05:00
  12 the RailMe trains the feed deletes are inside the alert: their GTFS times count from the start of the service
     day, an hour off the clock at night on the days the clocks change, and posix_window covers that reading too.
     2027-03-14, RailMe's 1:00 (0:00 EST) replaced by a highlighted 1:05 (1:05 EST); 2026-11-01, RailMe's 0:00
     (1:00 EDT) replaced by a highlighted 0:05 (0:05 EDT); 2027-03-14 whole-day alert, RailMe's 0:00 (23:00 EST on
     the Saturday) replaced by 0:05: each deleted train runs at least partly inside an impact period, no validator
     error, round trip OK;
     with --lead-hours 0 the communication starts at midnight, or at 23:00 EST on 3-13 when the service day does
  13 2027-03-14, --expire trip: a train printed 1:50 .. 1:58, 2:00 .. 2:18 is read as 4a, to 3:18 EDT, so at 3:30 EDT
     it is still in the feed (60 min after its last time at its latest reading, not an hour early), and the
     validator compares it (it differs from the print in the skipped hour, as documented); a typo row printed
     1:32 .. 1:56, 2:08, 1:59, 3:00 is read 2:08 as 3:08 EDT, its latest time, though it is not its largest printed
     time (3:00), so at 4:05 EDT it is still in the feed, and the validator compares it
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
DAY = [H(6, 0) + 30 * k for k in range(21)]   # RailMe trains 6:00 .. 16:00, printed the same (the builder wants 20+)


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
    """The real times of a train leaving at POSIX t0, stop by stop."""
    return [t0 + r * 60 for r in RUN]


def train(date, t0, jump=0, cell=None):
    """train_times of a westbound train, in stop order."""
    tt = B.train_times(date, {"direction": "westbound", "times": times_of("westbound", t0, jump, cell)})
    return [tt[st] for st in WB]


def rows(direction, t0s):
    """Rows printed as RailMe runs them, not highlighted."""
    return [(times_of(direction, t), False) for t in t0s]


def mk_parse(date, title, wb, eb, flags=()):
    """Two tables; wb, eb: rows [(times {station: minutes}, highlighted)] in printed order."""
    def trips(rs):
        return [{"row": i, "times": {st: "%02d:%02d" % (m // 60, m % 60) for st, m in tm.items()},
                 "highlighted": hl, "partial_highlight": False, "skipped": [], "missing": []}
                for i, (tm, hl) in enumerate(rs, 1)]
    return {"source_file": "synthetic.pdf", "title": "synthetic.pdf", "service_date": date.isoformat(),
            "confidence": "high", "agreement": {"agree": True, "disagreement_count": 0}, "human_check": False,
            "parse_flags": list(flags), "warnings": [], "legends": [],
            "directions": [{"direction": "westbound", "table": title, "trips": trips(wb)},
                           {"direction": "eastbound", "table": title, "trips": trips(eb)}]}


def mk_gtfs(name, wb, eb):
    """A static GTFS folder with westbound trains leaving at wb and eastbound at eb (minutes), every day."""
    path = os.path.join(OUT, name)
    os.makedirs(path)
    sid = {st: "S%d" % (i + 1) for i, st in enumerate(D.STATIONS_WB)}

    def w(fn, header, rs):
        with open(os.path.join(path, fn), "w") as f:
            f.write(",".join(header) + "\n")
            for r in rs:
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
    trips = [("W%04d" % t, "westbound", t) for t in wb] + [("E%04d" % t, "eastbound", t) for t in eb]
    w("trips.txt", ["route_id", "service_id", "trip_id", "trip_headsign", "direction_id", "shape_id"],
      [["1", "ALL", tid, "x", 0 if d == "westbound" else 1, "SH_%s" % d[0]] for tid, d, _ in trips])
    st_rows = []
    for tid, d, t0 in trips:
        for seq, (st, m) in enumerate(times_of(d, t0).items(), 1):
            hh = "%02d:%02d:00" % (m // 60, m % 60)
            st_rows.append([tid, hh, hh, sid[st], seq])
    w("stop_times.txt", ["trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence"], st_rows)
    return path


G = mk_gtfs("gtfs", DAY, DAY)
G_NIGHT = mk_gtfs("gtfs_night", [H(1, 0), H(1, 40), H(2, 0)] + DAY, [H(1, 34), H(2, 34)] + DAY)


def validate(od, gtfs, pj, now, tu="patco_trip_updates.pb"):
    v = subprocess.run(PY + [VALIDATE, "--gtfs", gtfs, "--trip-updates", os.path.join(od, tu),
                             "--alerts", os.path.join(od, "patco_alerts.pb"), "--parsed", pj, "--now", now,
                             "--printed-as-given", os.path.join(od, "printed_as_given.json")],
                       capture_output=True, text=True)
    return v.stdout + v.stderr


def build(name, date, title, wb, eb, now, flags=(), extra=("--policy", "owner"), gtfs=G):
    """Builder then validator on one PDF; returns (trip-updates feed, alerts feed, validator output, out dir, parse
    path), or (None, None, builder output, out dir, parse path) when the builder fails."""
    od = os.path.join(OUT, name)
    os.makedirs(od)
    pj = os.path.join(od, "in.parsed.json")
    json.dump(mk_parse(date, title, wb, eb, flags), open(pj, "w"), indent=0, sort_keys=True)
    url = "https://www.ridepatco.org/schedules/%s.pdf" % date.isoformat()
    p = subprocess.run(PY + [common.BUILD_FEED, "--gtfs", gtfs, "--static-version", "synthetic", "--feed-data-folder",
                             "synthetic", "--now", now, "--out-dir", od, "--reflected-text",
                             "--item", "%s,%s,%s" % (date.isoformat(), url, pj)] + list(extra),
                       capture_output=True, text=True)
    open(os.path.join(od, "build.log"), "w").write(p.stdout + p.stderr)
    if p.returncode != 0:
        return None, None, p.stdout + p.stderr, od, pj
    feed = rt.FeedMessage.FromString(open(os.path.join(od, "patco_trip_updates.pb"), "rb").read())
    alerts = rt.FeedMessage.FromString(open(os.path.join(od, "patco_alerts.pb"), "rb").read())
    vout = validate(od, gtfs, pj, now)
    open(os.path.join(od, "validate.log"), "w").write(vout)
    return feed, alerts, vout, od, pj


def of_kind(feed, rel):
    return {e.trip_update.trip.trip_id: e.trip_update for e in feed.entity
            if e.trip_update.trip.schedule_relationship == rel}


def stop_times(tu):
    return [s.arrival.scheduled_time for s in tu.stop_time_update]


def descriptor(tu):
    return (tu.trip.start_date, tu.trip.start_time)


def impact(alerts):
    return [(p.start, p.end) for e in alerts.entity for p in e.alert.impact_period]


def comm(alerts):
    return [(c.start if c.HasField("start") else None, c.end) for e in alerts.entity
            for c in e.alert.communication_period]


def round_trip_ok(vout):
    return "ERRORS: 0" in vout and "missing 0, extra 0 => OK" in vout


def round_trip_diff(vout):
    """The round-trip line's counts and the missing / extra lines, split into words."""
    return [ln.split() for ln in vout.splitlines() if ln.startswith(("round trip", "   missing", "   extra"))]


def deleted_outside(feed, alerts):
    """DELETED trips (W/E + minutes) whose RailMe run, its GTFS times after the start of its service day, has no time
    inside an impact period."""
    out = []
    for tid, tu in of_kind(feed, rt.TripDescriptor.DELETED).items():
        a = B.service_base(dt.datetime.strptime(tu.trip.start_date, "%Y%m%d").date()) + 60 * int(tid[1:])
        z = a + 60 * RUN[-1]
        if not any(s <= z and a <= e for s, e in impact(alerts)):
            out.append((tid, clock([a, z])))
    return out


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
check("4b printed 2:40 .. 2:58, 3:02 .. 3:08 (2:40 does not exist): 28 minutes of running time, to 3:08 EDT",
      train(SPRING, H(2, 40)) == run_of(utc(2027, 3, 14, 6, 40)), clock(train(SPRING, H(2, 40))))
check("4c printed 2:10 .. 2:38 (none exists): an hour earlier as well, 1:10 EST to 1:38 EST, before the 4b train",
      train(SPRING, H(2, 10)) == run_of(utc(2027, 3, 14, 6, 10)), clock(train(SPRING, H(2, 10))))

# ------------------------------------------------------------------ 5  2026-11-01 build
night = [times_of("westbound", H(0, 30)), times_of("westbound", H(1, 0)), times_of("westbound", H(1, 40), -60),
         times_of("westbound", H(1, 40)), times_of("westbound", H(2, 30))]
feed, alerts, vout, od5, pj5 = build("fall_back", FALL, "SUNDAY, 11/1", [(t, False) for t in night] + rows(
    "westbound", DAY), rows("eastbound", DAY), "2026-10-31T12:00")
ids = ["PATCO_SPECIAL_20261101_W_%s" % x for x in ("0030", "0100", "0102", "0140", "0230")]
new = of_kind(feed, rt.TripDescriptor.NEW) if feed else {}
check("5a builder ran; the five night rows are NEW (the day trains match RailMe)", sorted(new) == ids,
      vout if feed is None else sorted(new))
if sorted(new) == ids:
    t = new[ids[0]]
    check("5b printed 0:30 leaves at 0:30 EDT (04:30 UTC), an hour before the service day of 11-01 begins",
          stop_times(t)[0] == utc(2026, 11, 1, 4, 30) and B.service_base(FALL) == utc(2026, 11, 1, 5, 0),
          stop_times(t)[0])
    check("5c ... so it is on the service day of 10-31, at 24:30:00", descriptor(t) == ("20261031", "24:30:00"),
          descriptor(t))
    check("5d printed 1:00 (1:00 EDT): the first of 11-01's service day, 00:00:00",
          stop_times(new[ids[1]])[0] == utc(2026, 11, 1, 5, 0)
          and descriptor(new[ids[1]]) == ("20261101", "00:00:00"), descriptor(new[ids[1]]))
    check("5e the crossing train: as 3a, 00:40:00 of the service day",
          stop_times(new[ids[2]]) == run_of(utc(2026, 11, 1, 5, 40))
          and descriptor(new[ids[2]]) == ("20261101", "00:40:00"), clock(stop_times(new[ids[2]])))
    check("5f the standard-time train: as 3b, 01:40:00 of the service day",
          stop_times(new[ids[3]]) == run_of(utc(2026, 11, 1, 6, 40))
          and descriptor(new[ids[3]]) == ("20261101", "01:40:00"), clock(stop_times(new[ids[3]])))
    t = new[ids[4]]
    check("5g printed 2:30 leaves at 2:30 EST (07:30 UTC), 02:30:00 of the service day",
          stop_times(t)[0] == utc(2026, 11, 1, 7, 30) and descriptor(t) == ("20261101", "02:30:00"), descriptor(t))
    check("5h the whole-day alert starts at midnight EDT (04:00 UTC), before the 0:30 train",
          len(impact(alerts)) == 1 and impact(alerts)[0][0] == utc(2026, 11, 1, 4, 0), impact(alerts))
    check("5i validator: no error, round trip OK (the 0:30 train counts for 11-01)", round_trip_ok(vout), vout[-800:])
    # a wrong start_date: the crossing train put on 10-31
    for e in feed.entity:
        if e.id == ids[2]:
            e.trip_update.trip.start_date = "20261031"
    open(os.path.join(od5, "wrong_start_date.pb"), "wb").write(feed.SerializeToString())
    v = validate(od5, G, pj5, "2026-10-31T12:00", tu="wrong_start_date.pb")
    check("5j validator: the crossing train on 10-31 is an error (only a train with a stop before 1:00 may be)",
          "tu %s: start_date 20261031, but the entity id names 20261101" % ids[2] in v, v[-600:])

# ------------------------------------------------------------------ 6  the wording check
feed, alerts, vout, _, _ = build("fall_back_only_0030", FALL, "SUNDAY, 11/1",
                                 [(times_of("westbound", H(0, 30)), False)] + rows("westbound", DAY),
                                 rows("eastbound", DAY), "2026-10-31T12:00")
new = of_kind(feed, rt.TripDescriptor.NEW) if feed else {}
check("6a builder ran; one NEW train, on 10-31", feed is not None and len(feed.entity) == 1
      and [descriptor(t) for t in new.values()] == [("20261031", "24:30:00")], vout if feed is None else sorted(new))
if feed is not None:
    probs, per = HR.wording_check(alerts, feed)
    check("6b the alert's wording says the trip updates are in the file, and the wording check agrees",
          not probs and [x["wording"] for x in per] == ["reflected"] and per[0]["trip_updates_for_date"], (probs, per))
    check("6c validator: no error, round trip OK", round_trip_ok(vout), vout[-800:])

# ------------------------------------------------------------------ 7  2026-11-01 at 1:59 EDT, trip by trip
feed, alerts, vout, _, _ = build("fall_back_0159", FALL, "SUNDAY, 11/1", [(t, False) for t in night] + rows(
    "westbound", DAY), rows("eastbound", DAY), "2026-11-01T01:59",
    extra=("--policy", "owner", "--expire", "trip", "--lead-hours", "0"))
new = of_kind(feed, rt.TripDescriptor.NEW) if feed else {}
check("7a at 1:59 EDT the 0:30 train is still in the feed (kept until 1:58 standard time)",
      "PATCO_SPECIAL_20261101_W_0030" in new, vout if feed is None else sorted(new))
check("7b the alert's communication and impact start at midnight EDT; no validator error",
      feed is not None and comm(alerts)[0][0] == utc(2026, 11, 1, 4, 0) and impact(alerts)[0][0] == utc(2026, 11, 1, 4, 0)
      and "ERRORS: 0" in vout, (comm(alerts) if alerts else None, vout[-600:]))

# ------------------------------------------------------------------ 8  2027-03-14 build
feed, alerts, vout, _, _ = build("spring_forward", SPRING, "SUNDAY, 3/14",
                                 [(times_of("westbound", H(0, 30)), False), (times_of("westbound", H(1, 50), 60), False),
                                  (times_of("westbound", H(2, 40)), False), (times_of("westbound", H(3, 30)), False)]
                                 + rows("westbound", DAY), rows("eastbound", DAY), "2027-03-13T12:00")
ids = ["PATCO_SPECIAL_20270314_W_%s" % x for x in ("0030", "0150", "0240", "0330")]
new = of_kind(feed, rt.TripDescriptor.NEW) if feed else {}
check("8a builder ran; the four night rows are NEW", sorted(new) == ids, vout if feed is None else sorted(new))
if sorted(new) == ids:
    t = new[ids[0]]
    check("8b printed 0:30 leaves at 0:30 EST (05:30 UTC); the service day began at 23:00 EST, so 01:30:00",
          stop_times(t)[0] == utc(2027, 3, 14, 5, 30) and descriptor(t) == ("20270314", "01:30:00"), descriptor(t))
    check("8c the crossing train and the one printed from 2:40: as 4a and 4b",
          stop_times(new[ids[1]]) == run_of(utc(2027, 3, 14, 6, 50))
          and stop_times(new[ids[2]]) == run_of(utc(2027, 3, 14, 6, 40))
          and descriptor(new[ids[2]]) == ("20270314", "02:40:00"), clock(stop_times(new[ids[2]])))
    t = new[ids[3]]
    check("8d printed 3:30 leaves at 3:30 EDT (07:30 UTC), 03:30:00 of the service day",
          stop_times(t)[0] == utc(2027, 3, 14, 7, 30) and descriptor(t) == ("20270314", "03:30:00"), descriptor(t))
    rt_ = round_trip_diff(vout)
    check("8e validator: no error; the round trip differs only by the train printed 2:40 (read as 1:40)",
          "ERRORS: 0" in vout and len(rt_) == 3 and rt_[0][-6:] == ["missing", "1,", "extra", "1", "=>", "MISMATCH"]
          and rt_[1:] == [["missing", "westbound", "first=02:40"], ["extra", "westbound", "first=01:40"]], rt_)

# ------------------------------------------------------------------ 9  alert windows
check("9a posix_window, 2027-03-14 2:05 .. 2:33: 1:05 EST .. 3:33 EDT (both readings of the skipped hour)",
      B.posix_window(SPRING, H(2, 5), H(2, 33)) == (utc(2027, 3, 14, 6, 5), utc(2027, 3, 14, 7, 33)))
check("9b posix_window, 2026-11-01 1:02 .. 1:58: 1:02 EDT .. 1:58 EST (both 1:00-1:59 hours)",
      B.posix_window(FALL, H(1, 2), H(1, 58)) == (utc(2026, 11, 1, 5, 2), utc(2026, 11, 1, 6, 58)))
check("9c posix_window, 2027-03-14 1:59 .. 3:05: to 3:59 EDT, which a train printed 2:59 can be (from 0:59 EST: see 12)",
      B.posix_window(SPRING, H(1, 59), H(3, 5)) == (utc(2027, 3, 14, 5, 59), utc(2027, 3, 14, 7, 59)))
wb9 = rows("westbound", [H(1, 0), H(1, 40)]) + [(times_of("westbound", H(2, 5)), True)] + rows("westbound", DAY)
eb9 = rows("eastbound", [H(1, 34)]) + [(times_of("eastbound", H(3, 2)), True)] + rows("eastbound", DAY)
feed, alerts, vout, _, _ = build("spring_windows", SPRING, "SUNDAY, 3/14", wb9, eb9, "2027-03-13T12:00", gtfs=G_NIGHT)
new = of_kind(feed, rt.TripDescriptor.NEW) if feed else {}
gone = sorted(of_kind(feed, rt.TripDescriptor.DELETED)) if feed else []
check("9d builder ran; RailMe's 2:00 westbound and 2:34 eastbound are replaced by the highlighted 2:05 and 3:02",
      gone == ["E0154", "W0120"], (vout if feed is None else (gone, sorted(new))))
if feed is not None:
    outside = [(tid, x) for tid, tu in new.items() for x in stop_times(tu)
               if not any(a <= x <= b for a, b in impact(alerts))]
    check("9e every stop of the added trains is inside an impact period", new and not outside, (impact(alerts), outside))
    check("9f validator: no error (every impact period inside the communication period)", "ERRORS: 0" in vout,
          vout[-800:])
    check("9g the communication period ends at 3:33 EDT, the latest reading of the 2:05 train's window",
          [c[1] for c in comm(alerts)] == [utc(2027, 3, 14, 7, 33)], (comm(alerts), impact(alerts)))
    check("9h the deleted RailMe trains (W0120 from 1:00 EST, E0154 from 1:34 EST) run at least partly inside an "
          "impact period",
          not deleted_outside(feed, alerts), deleted_outside(feed, alerts))

# ------------------------------------------------------------------ 10  a SCHEDULED retime
wb10 = [(times_of("westbound", H(1, 2)), True), (times_of("westbound", H(1, 42)), True)] + rows("westbound",
                                                                                                [H(2, 0)] + DAY)
feed, alerts, vout, _, _ = build("fall_back_scheduled", FALL, "SUNDAY, 11/1", wb10, rows("eastbound", [H(1, 34),
                                 H(2, 34)] + DAY), "2026-10-31T12:00", extra=("--policy", "v3i", "--retimed-as",
                                                                             "scheduled"), gtfs=G_NIGHT)
sch = of_kind(feed, rt.TripDescriptor.SCHEDULED) if feed else {}
got = {tid: [s.arrival.time for s in tu.stop_time_update] for tid, tu in sch.items()}
check("10a RailMe's 1:00 train retimed to 1:02 .. 1:30: SCHEDULED, read in daylight time (1:02 EDT to 1:30 EDT)",
      got.get("W0060") == run_of(utc(2026, 11, 1, 5, 2)), (vout if feed is None else (sorted(sch), got)))
check("10b RailMe's 1:40 train retimed to 1:42 .. 2:10: SCHEDULED, read in standard time (1:42 EST to 2:10 EST)",
      got.get("W0100") == run_of(utc(2026, 11, 1, 6, 42)), (sorted(sch), got.get("W0100") and clock(got["W0100"])))
check("10c validator: no error, round trip OK", round_trip_ok(vout), vout[-800:])

# ------------------------------------------------------------------ 11  an ordinary day, a typo row
ORD = dt.date(2026, 12, 2)
flag = {"kind": "nonmonotonic_trip", "direction": "westbound", "table": "WEDNESDAY, 12/2", "row": 1, "notify": True}
feed, alerts, vout, _, _ = build("typo_ordinary", ORD, "WEDNESDAY, 12/2",
                                 [(times_of("westbound", H(22, 0), cell=(WB[2], H(21, 53))), False)]
                                 + rows("westbound", DAY), rows("eastbound", DAY), "2026-12-01T12:00", flags=[flag])
new = of_kind(feed, rt.TripDescriptor.NEW) if feed else {}
check("11a builder ran; the typo row is NEW", len(new) == 1, vout if feed is None else sorted(new))
if len(new) == 1:
    t = list(new.values())[0]
    check("11b start_time is the first stop, 22:00:00; the times are as printed (21:53 third)",
          descriptor(t) == ("20261202", "22:00:00")
          and stop_times(t) == [B.posix(ORD, H(22, 0) + m) for m in [0, 2, -7] + RUN[3:]],
          (descriptor(t), clock(stop_times(t))))
    check("11c validator: no error (times decrease is a note for a row printed so), round trip OK",
          round_trip_ok(vout) and "printed as given" in vout, vout[-800:])
flag = {"kind": "nonmonotonic_trip", "direction": "westbound", "table": "SUNDAY, 11/1", "row": 1, "notify": True}
feed, alerts, vout, _, _ = build("fall_back_typo", FALL, "SUNDAY, 11/1",
                                 [(times_of("westbound", H(1, 5), cell=(WB[2], H(0, 58))), False)]
                                 + rows("westbound", DAY), rows("eastbound", DAY), "2026-10-31T12:00", flags=[flag])
new = of_kind(feed, rt.TripDescriptor.NEW) if feed else {}
check("11d 2026-11-01, a typo row 1:05, 1:07, 0:58, ...: on 10-31 at 25:05:00 (its 0:58 stop is before 11-01's "
      "service day); no validator error", [descriptor(t) for t in new.values()] == [("20261031", "25:05:00")]
      and round_trip_ok(vout), (vout if feed is None else [descriptor(t) for t in new.values()], vout[-600:]))

# ------------------------------------------------------------------ 12  deleted RailMe trains in the alert
check("12a posix_window, 2027-03-14 0:00 .. 0:28: from 23:00 EST on 3-13, RailMe's 00:00:00 (its service day began then)",
      B.posix_window(SPRING, 0, 28) == (utc(2027, 3, 14, 4, 0), utc(2027, 3, 14, 5, 28)))
check("12b posix_window, 2026-11-01 0:00 .. 0:28: to 1:28 EDT, RailMe's 00:28:00 (its service day began at 1:00 EDT)",
      B.posix_window(FALL, 0, 28) == (utc(2026, 11, 1, 4, 0), utc(2026, 11, 1, 5, 28)))
G_MID = mk_gtfs("gtfs_midnight", [H(0, 0)] + DAY, DAY)
for n, name, date, gtfs, wb, eb, want, what, start in [
        ("12c", "spring_deleted_0100", SPRING, G_NIGHT,
         [(times_of("westbound", H(1, 5)), True)] + rows("westbound", [H(1, 40), H(2, 0)] + DAY),
         rows("eastbound", [H(1, 34), H(2, 34)] + DAY), "W0060", "2027-03-14, RailMe's 1:00 (0:00 EST) -> highlighted 1:05",
         utc(2027, 3, 14, 4, 0)),
        ("12d", "fall_deleted_0000", FALL, G_MID, [(times_of("westbound", H(0, 5)), True)] + rows("westbound", DAY),
         rows("eastbound", DAY), "W0000", "2026-11-01, RailMe's 0:00 (1:00 EDT) -> highlighted 0:05",
         utc(2026, 11, 1, 4, 0)),
        ("12e", "spring_whole_day_0000", SPRING, G_MID, [(times_of("westbound", H(0, 5)), False)]
         + rows("westbound", DAY), rows("eastbound", DAY), "W0000", "2027-03-14 whole day, RailMe's 0:00 (23:00 EST) -> 0:05",
         utc(2027, 3, 14, 4, 0))]:
    title = "SUNDAY, %d/%d" % (date.month, date.day)
    feed, alerts, vout, _, _ = build(name, date, title, wb, eb, "%sT12:00" % (date - dt.timedelta(days=1)).isoformat(),
                                     extra=("--policy", "owner", "--lead-hours", "0"), gtfs=gtfs)
    gone = sorted(of_kind(feed, rt.TripDescriptor.DELETED)) if feed else None
    out = deleted_outside(feed, alerts) if feed else None
    check("%s %s: the deleted train runs at least partly inside an impact period; --lead-hours 0 starts the "
          "communication at %s, "
          "the earlier of midnight and the service day's start; round trip OK" % (n, what, clock([start])[0]),
          gone == [want] and not out and feed and [c[0] for c in comm(alerts)] == [start] and round_trip_ok(vout),
          vout[-600:] if feed is None else (gone, out, clock([x for p in impact(alerts) for x in p]), comm(alerts),
                                            vout[-400:]))

# ------------------------------------------------------------------ 13  --expire trip, a train read before the change
feed, alerts, vout, _, _ = build("spring_expire_trip", SPRING, "SUNDAY, 3/14",
                                 [(times_of("westbound", H(1, 50)), False)] + rows("westbound", DAY),
                                 rows("eastbound", DAY), "2027-03-14T03:30", extra=("--policy", "owner", "--expire", "trip"))
t = (of_kind(feed, rt.TripDescriptor.NEW) if feed else {}).get("PATCO_SPECIAL_20270314_W_0150")
check("13a printed 1:50 .. 1:58, 2:00 .. 2:18: 1:50 EST to 3:18 EDT (as 4a), still in the feed at 3:30 EDT",
      t is not None and stop_times(t) == run_of(utc(2027, 3, 14, 6, 50)),
      vout if feed is None else (t and clock(stop_times(t))))
rt_ = round_trip_diff(vout)
check("13b validator: no error; the round trip compares it (missing as printed, extra as read: 2:00 is 3:00 EDT)",
      "ERRORS: 0" in vout and len(rt_) == 3 and rt_[0][-6:] == ["missing", "1,", "extra", "1", "=>", "MISMATCH"]
      and rt_[1:] == [["missing", "westbound", "first=01:50"], ["extra", "westbound", "first=01:50"]], rt_)

flag = {"kind": "nonmonotonic_trip", "direction": "westbound", "table": "SUNDAY, 3/14", "row": 1, "notify": True}
feed, alerts, vout, _, _ = build("spring_expire_trip_typo", SPRING, "SUNDAY, 3/14",
                                 [(times_of("westbound", H(1, 32), 60, cell=(WB[11], H(2, 8))), False)]
                                 + rows("westbound", DAY), rows("eastbound", DAY), "2027-03-14T04:05", flags=[flag],
                                 extra=("--policy", "owner", "--expire", "trip"))
t = (of_kind(feed, rt.TripDescriptor.NEW) if feed else {}).get("PATCO_SPECIAL_20270314_W_0132")
rt_ = round_trip_diff(vout)
check("13c a typo row 1:32 .. 1:56, 2:08, 1:59, 3:00: its 2:08 is 3:08 EDT, so it is still in the feed at 4:05 EDT; "
      "no validator error, and the round trip compares it (missing as printed, extra as read)",
      t is not None and stop_times(t)[11] == utc(2027, 3, 14, 7, 8) and "ERRORS: 0" in vout and len(rt_) == 3
      and rt_[0][-6:] == ["missing", "1,", "extra", "1", "=>", "MISMATCH"]
      and rt_[1:] == [["missing", "westbound", "first=01:32"], ["extra", "westbound", "first=01:32"]],
      vout[-800:] if t is None else (clock(stop_times(t)), rt_))

print("FAILED: %s" % FAIL if FAIL else "ALL OK")
sys.exit(1 if FAIL else 0)
