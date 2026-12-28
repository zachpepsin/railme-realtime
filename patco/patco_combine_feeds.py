#!/usr/bin/env python3
"""Merge an alerts FeedMessage and a trip-updates FeedMessage into ONE GTFS-RT FeedMessage, realtime.pb.

realtime.pb is the one published PATCO file. feedData lists it under the existing key realtimeFeeds, so RailMe 4.0.x
(alerts only) and 4.1 (alerts and trip updates) both read it. Mixing entity types in one FeedMessage is allowed by
the spec ("A feed may, although not required to, combine entities of different types",
gtfs-realtime/spec/en/README.md). Deterministic, no network.

Rules:
- Both inputs must be FULL_DATASET with a nonzero header.timestamp and the same gtfs_realtime_version (and the same
  feed_version if both set it); entity ids must be unique across the two files; every alerts-file entity must be an
  Alert and every trip-updates-file entity a TripUpdate.
- The header is copied from the trip-updates file when that file is used, else from the alerts file.
- Alert entities first, then trip-update entities, each in input order.
- header.timestamp:
    --timestamp N                   exactly N.
    --state F and/or --prev-feed P  the heartbeat rule: max(--now-ts, every previous timestamp + 1), where the
                                    previous timestamps are those of the published file P and of the state F. So it
                                    strictly increases on every run that writes a file, whether or not the content
                                    changed, and never moves backwards (RailMe reprocesses a feed only when
                                    header.timestamp is greater than the last one it processed). content_changed in
                                    the report compares the hash of the message with header.timestamp cleared
                                    (deterministic serialization) with that of the newest previous file. The new
                                    {hash, timestamp, sha256} goes to --state-out (default: F); the caller makes it
                                    the state only after the file is really published.
    neither                         max(alerts timestamp, trip-updates timestamp).
- Failure isolation: if the trip-updates file is missing, unreadable or fails a check, and --alerts-only-on-tu-error
  is given, an alerts-only file is written and the exit code is 3 (the caller raises a notification). Without that
  option (or --force-alerts-only) such a problem is fatal (exit 2). Any problem with the alerts file is fatal.
  --fallback-alerts F: in that alerts-only case use F instead of --alerts. Pass the alerts built with the "not
  reflected in RailMe" wording here, because the alerts in --alerts may leave that out for dates whose trip updates
  would have been in the file.
  --force-alerts-only REASON: alerts only (the fallback alerts if given) whatever the trip-updates file holds, exit 3.
  The hourly job uses it when a check of the trip updates or of the combined file fails (for example, the validator
  rejects the trip updates).

Exit codes: 0 combined file written; 3 alerts-only file written; 2 fatal problem, nothing written.

Usage: patco_combine_feeds.py --alerts A.pb --trip-updates T.pb --out C.pb [--timestamp N]
                              [--alerts-only-on-tu-error [--fallback-alerts F.pb]] [--report R.json]
                              [--state S.json [--state-out S2.json]] [--prev-feed PUBLISHED.pb] [--now-ts N]
                              [--force-alerts-only REASON]
"""
import argparse, hashlib, json, os, sys
from google.transit import gtfs_realtime_pb2 as g


def load(path):
    m = g.FeedMessage()
    with open(path, "rb") as f:
        m.ParseFromString(f.read())
    return m


def semantic_hash(m):
    """sha256 of the message with header.timestamp cleared (the builder's finalize() rule)."""
    c = g.FeedMessage()
    c.CopyFrom(m)
    c.header.ClearField("timestamp")
    return hashlib.sha256(c.SerializeToString(deterministic=True)).hexdigest()


def check_part(m, kind):
    probs = []
    if m.header.incrementality != g.FeedHeader.FULL_DATASET:
        probs.append(f"{kind}: incrementality is not FULL_DATASET")
    if not m.header.timestamp:
        probs.append(f"{kind}: header.timestamp missing or 0 (RailMe never processes such a feed)")
    for e in m.entity:
        want = "alert" if kind == "alerts" else "trip_update"
        if not e.HasField(want):
            probs.append(f"{kind}: entity {e.id!r} is not a {want}")
    return probs


def previous(state_path, prev_feed):
    """Previously published content: [(source, hash, timestamp)], most authoritative first."""
    out = []
    if prev_feed and os.path.exists(prev_feed):
        try:
            pf = load(prev_feed)
            if pf.header.timestamp:
                out.append(("prev_feed", semantic_hash(pf), int(pf.header.timestamp)))
        except Exception:  # an unreadable previous file only loses its hash, never the monotonic timestamp of state
            pass
    if state_path and os.path.exists(state_path):
        with open(state_path) as f:
            st = json.load(f)
        if st.get("timestamp"):
            out.append(("state", st.get("hash"), int(st["timestamp"])))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--alerts", required=True)
    ap.add_argument("--trip-updates", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--timestamp", type=int)
    ap.add_argument("--alerts-only-on-tu-error", action="store_true")
    ap.add_argument("--fallback-alerts")
    ap.add_argument("--report")
    ap.add_argument("--state", help="JSON {hash, timestamp} of the last published combined file")
    ap.add_argument("--state-out", help="where to write the new state (default: --state)")
    ap.add_argument("--prev-feed", help="the currently published combined file (its timestamp and hash)")
    ap.add_argument("--now-ts", type=int, help="POSIX time of this run (default: max of the parts' timestamps)")
    ap.add_argument("--force-alerts-only", metavar="REASON")
    a = ap.parse_args()
    report = {"alerts": a.alerts, "trip_updates": a.trip_updates, "out": a.out, "problems": [], "mode": None}

    try:
        al = load(a.alerts)
    except Exception as ex:  # fatal: alerts are the part every client needs
        print(f"FATAL alerts file unreadable: {ex}", file=sys.stderr)
        return 2
    p = check_part(al, "alerts")
    if p:
        more = f" (+{len(p) - 5} more)" if len(p) > 5 else ""
        print("FATAL " + "; ".join(p[:5]) + more, file=sys.stderr)
        return 2

    tu, tu_probs = None, []
    try:
        tu = load(a.trip_updates)
        tu_probs = check_part(tu, "trip_updates")
        if tu.header.gtfs_realtime_version != al.header.gtfs_realtime_version:
            tu_probs.append("gtfs_realtime_version differs between files")
        if (tu.header.HasField("feed_version") and al.header.HasField("feed_version")
                and tu.header.feed_version != al.header.feed_version):
            tu_probs.append("feed_version differs between files")
        ids = [e.id for e in al.entity]
        seen = set(ids)
        for e in tu.entity:
            if e.id in seen:
                tu_probs.append(f"duplicate entity id {e.id!r}")
            seen.add(e.id)
    except Exception as ex:
        tu_probs.append(f"trip_updates file unreadable: {ex}")
    if a.force_alerts_only:
        tu_probs.append(f"forced alerts only: {a.force_alerts_only}")

    if tu_probs and not (a.alerts_only_on_tu_error or a.force_alerts_only):
        print("FATAL " + "; ".join(tu_probs), file=sys.stderr)
        return 2

    out = g.FeedMessage()
    use_tu = tu is not None and not tu_probs
    if not use_tu and a.fallback_alerts:
        try:
            al = load(a.fallback_alerts)
        except Exception as ex:
            print(f"FATAL fallback alerts file unreadable: {ex}", file=sys.stderr)
            return 2
        p = check_part(al, "alerts")
        if p:
            print("FATAL fallback " + "; ".join(p[:5]), file=sys.stderr)
            return 2
        report["fallback_alerts"] = a.fallback_alerts
    out.header.CopyFrom(tu.header if use_tu else al.header)
    for e in al.entity:
        out.entity.add().CopyFrom(e)
    if use_tu:
        for e in tu.entity:
            out.entity.add().CopyFrom(e)
    parts_ts = max(al.header.timestamp, tu.header.timestamp if use_tu else 0)
    stateful = bool(a.state or a.prev_feed)
    if a.timestamp:
        out.header.timestamp = a.timestamp
    elif stateful:
        h = semantic_hash(out)
        prev = previous(a.state, a.prev_feed)
        # heartbeat: every published file gets a new timestamp, so it says when the job last checked
        now_ts = a.now_ts if a.now_ts else parts_ts
        out.header.timestamp = max([now_ts] + [x[2] + 1 for x in prev])
        report["timestamp_rule"] = "heartbeat: max(now, previous + 1)" if prev else "first publish: now"
        newest = max(prev, key=lambda x: x[2]) if prev else None
        report["content_changed"] = newest is None or newest[1] != h
        report["sha256_semantic"] = h
        report["previous"] = [{"source": s_, "hash": h_, "timestamp": t_} for s_, h_, t_ in prev]
    else:
        out.header.timestamp = parts_ts
    data = out.SerializeToString(deterministic=True)  # raises if a proto2 required field is missing
    back = g.FeedMessage()
    back.ParseFromString(data)
    n_al = sum(1 for e in back.entity if e.HasField("alert"))
    n_tu = sum(1 for e in back.entity if e.HasField("trip_update"))
    assert n_al == len(al.entity) and n_tu == (len(tu.entity) if use_tu else 0)
    ids = [e.id for e in back.entity]
    assert len(ids) == len(set(ids)), "duplicate entity ids in the combined file"
    tmp = a.out + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, a.out)
    report.update(mode="combined" if use_tu else "alerts_only", problems=tu_probs, bytes=len(data),
                  alerts_entities=n_al, trip_update_entities=n_tu, header_timestamp=out.header.timestamp,
                  sha256=hashlib.sha256(data).hexdigest())
    if stateful:
        so = a.state_out or a.state
        if so:
            with open(so, "w") as f:
                json.dump({"hash": report["sha256_semantic"], "timestamp": out.header.timestamp,
                           "sha256": report["sha256"]}, f, indent=1, sort_keys=True)
            report["state_out"] = so
    if a.report:
        with open(a.report, "w") as f:
            json.dump(report, f, indent=1, sort_keys=True)
    print(json.dumps(report, sort_keys=True))
    return 0 if use_tu else 3


if __name__ == "__main__":
    sys.exit(main())
