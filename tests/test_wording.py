#!/usr/bin/env python3
"""Alert wording.

run:  python -I tests/test_wording.py

The owner decided (2026-12-27) that an alert no longer says "RailMe's schedule shows the special train times".
What this proves:
- patco_build_feed.alert_text: the alert of a date whose trip updates are in the file ends right after
  "special schedule" (or "... for EASTBOUND/WESTBOUND trains"); every other alert ends "that is not reflected in
  RailMe."; neither says anything about what RailMe shows.
- patco_hourly.wording_check: the short ("reflected") ending without that date's trip updates in the file is a
  problem; an alert with neither ending is a problem; the "not reflected" ending is always allowed.
"""
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common  # noqa: E402,F401  (puts patco/ on sys.path)
import patco_build_feed as B  # noqa: E402
import patco_hourly as H  # noqa: E402
from google.transit import gtfs_realtime_pb2 as rt  # noqa: E402

fails = []


def check(name, ok, detail=""):
    print("%s  %s%s" % ("ok  " if ok else "FAIL", name, "" if ok else "  :: %r" % (detail,)))
    if not ok:
        fails.append(name)


D = dt.date(2026, 12, 26)
SHAPES = [
    ("whole day", dict(windows_by_dir={}, whole_day=True), "On December 26th, PATCO is operating on a special schedule"),
    ("whole day, one direction", dict(windows_by_dir={}, whole_day=True, whole_dir="westbound"),
     "On December 26th, PATCO is operating on a special schedule for WESTBOUND trains"),
    ("window, one direction", dict(windows_by_dir={"eastbound": [(600, 900)]}, whole_day=False),
     "On December 26th, from 10:00am to 3:00pm, PATCO is operating on a special schedule for EASTBOUND trains"),
    ("two windows, both directions",
     dict(windows_by_dir={"eastbound": [(600, 700)], "westbound": [(1000, 1100)]}, whole_day=False),
     "On December 26th, from 10:00am to 11:40am and from 4:40pm to 6:20pm, PATCO is operating on a special schedule"),
]
for name, kw, stem in SHAPES:
    _, refl = B.alert_text(D, reflected=True, **kw)
    _, plain = B.alert_text(D, reflected=False, **kw)
    check("alert_text %s, trip updates in file: %r" % (name, refl), refl == stem + ".", refl)
    check("alert_text %s, no trip updates: %r" % (name, plain), plain == stem + " that is not reflected in RailMe.", plain)
    for txt in (refl, plain):
        check("no claim about what RailMe shows (%s)" % name, "shows" not in txt and "RailMe's" not in txt, txt)
    check("wording_check sees the reflected ending (%s)" % name,
          bool(H.REFLECTED_END.search(refl)) and H.NOT_REFLECTED not in refl, refl)
    check("wording_check sees the plain ending (%s)" % name,
          not H.REFLECTED_END.search(plain) and H.NOT_REFLECTED in plain, plain)


def feeds(alerts, tu_dates):
    """An alerts feed (one alert per (yyyymmdd, text)) and a trip-updates feed (one trip update per yyyymmdd)."""
    a, t = rt.FeedMessage(), rt.FeedMessage()
    for i, (ymd, text) in enumerate(alerts):
        e = a.entity.add(id="PATCO_%s_ALERT_%d" % (ymd, i))
        e.alert.description_text.translation.add(text=text, language="en")
        y, m, d = int(ymd[:4]), int(ymd[4:6]), int(ymd[6:])
        start = int(dt.datetime(y, m, d, 4, 0, tzinfo=H.TZ).timestamp())
        e.alert.active_period.add(start=start, end=start + 20 * 3600)
        e.alert.communication_period.add(start=start, end=start + 20 * 3600)
        e.alert.impact_period.add(start=start, end=start + 20 * 3600)
    for ymd in tu_dates:
        e = t.entity.add(id="PATCO_SPECIAL_%s_W_1000" % ymd)
        e.trip_update.trip.trip_id = e.id
        e.trip_update.trip.start_date = ymd
    return a, t


_, R = B.alert_text(D, {}, True, True)
_, P = B.alert_text(D, {}, True, False)
dates_ok = H.alert_dates(feeds([("20261226", R)], [])[0].entity[0])
check("alert_dates reads the service date of a test alert", dates_ok == "20261226", dates_ok)
probs, _ = H.wording_check(*feeds([("20261226", R)], ["20261226"]))
check("reflected ending with that date's trip updates: no problem", probs == [], probs)
probs, _ = H.wording_check(*feeds([("20261226", R)], ["20261227"]))
check("reflected ending without that date's trip updates: problem", len(probs) == 1 and "20261226" in probs[0], probs)
probs, _ = H.wording_check(*feeds([("20261226", P)], []))
check("plain ending without trip updates: no problem", probs == [], probs)
probs, _ = H.wording_check(*feeds([("20261226", P)], ["20261226"]))
check("plain ending with trip updates (the plain fallback file): no problem", probs == [], probs)
probs, _ = H.wording_check(*feeds([("20261226", "On December 26th, PATCO is operating on a special schedule. "
                                                "RailMe's schedule shows the special train times.")], ["20261226"]))
check("the old two-sentence text has neither ending: problem", len(probs) == 1 and "neither" in probs[0], probs)
probs, _ = H.wording_check(*feeds([("20261226", "Special schedule today")], ["20261226"]))
check("a text with neither ending: problem", len(probs) == 1 and "neither" in probs[0], probs)

print("ALL OK" if not fails else "%d FAILED" % len(fails))
sys.exit(1 if fails else 0)
