#!/usr/bin/env python3
"""patco_hourly.py end to end (discovery -> parse -> build -> combine -> validate -> publish).

run:  python -I tests/test_end_to_end.py        (writes under tests/_out/end_to_end/; about 2 minutes)

Every case runs patco_hourly.py --offline in a child process (python -I) and checks what it published in the ONE file
<out>/site/patco/realtime.pb, decoded independently here (python bindings) and, when Java is set up, with the Java
bindings 0.2.0 that RailMe 4.1 uses. The Java step is optional: set GTFS_RT_JAVA_CLASSPATH to the gtfs-realtime-bindings
0.2.0 jar and the protobuf-java jar (joined with ':'); the test then compiles tests/java/CheckRealtime.java into
tests/_out/end_to_end/java_classes and runs it on every published file. Without it (or without java/javac on PATH)
each Java check prints a "skip" line and the summary line counts them. Cases:
  A  the live run of 2026-12-26 (saved page + its fetch cache): trip updates within --tu-horizon-days -> "reflected"
     wording; every PDF parsed in the child process equals fixtures/expected_parses/
  B  the same with --tu-horizon-days 0: 12-27 beyond the horizon -> no 12-27 trip updates, its alert is plain
  C  a listed file with no local copy (unfetched) -> alert only, plain wording, no crash
  D  trip-update build failure for one date (builder test hook) -> that date plain, no trip updates, exit 3, issue
  E  unreadable trip-updates part (orchestrator test hook) -> alerts only, all plain, exit 3, issue
  F  split pair (EB-only + WB-only PDFs listed for one date): discovery split_by_direction -> one decision; with the
     parses injected the trip updates equal those of the two-direction PDF (G); with the real parser (H) each
     one-direction PDF fails the parser's confidence check -> alert only (a known parser limitation)
  I/J/K  date rule end to end: title + link text agree against the file name -> published on that date; no two
     agree -> alert only on the link-text date + issue; file name only -> undated, nothing published + issue
  L  header.timestamp (heartbeat): every publishing run -> max(run time, previous + 1), changed content or not
     (strictly larger also when --now goes backwards); lost state dir -> seeded from the published file
  M  determinism: two fresh runs on the same inputs -> byte-identical realtime.pb / notifications.json / summary
  N  page not authoritative -> exit 2 and the previous realtime.pb untouched
Every published file is also checked for: FULL_DATASET, alerts first, unique entity ids, validator 0 errors, and no
other file in the published site dir (no alerts.pb / 4.0.x file).
Inputs: fixtures/web/ (the saved live page and PDFs), fixtures/live_run_2026-12-26_file_index.json (rebuilt into
a fetch cache), fixtures/patco_20251201_faresV2 (RailMe's GTFS), fixtures/expected_parses/. Made here, under
tests/_out/end_to_end/fixtures: EB-only / WB-only PDFs cut from the real 12-02 PDF (PyMuPDF redaction of the other
half), the 12-26 PDF with its title removed, and saved pages modelled on the live markup.
"""
import copy
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common  # noqa: E402  (puts patco/ on sys.path)

PY = sys.executable
HOURLY = common.HOURLY
FARES = common.GTFS
FOLDER = common.GTFS_FOLDER
LIVE_PAGE = common.LIVE_PAGE
JAVA_SRC = os.path.join(common.TESTS, "java", "CheckRealtime.java")
JAVA_JARS = os.environ.get("GTFS_RT_JAVA_CLASSPATH", "")
# the alert of a date with trip updates ends right after "special schedule" (owner decision 2026-12-27)
REFLECTED_END = re.compile(r"PATCO is operating on a special schedule(?: for (?:WESTBOUND|EASTBOUND) trains)?\.$")
PLAIN = "not reflected in RailMe"
R = "https://www.ridepatco.org/schedules/"
from google.transit import gtfs_realtime_pb2 as rt  # noqa: E402

OUT = common.out_dir("end_to_end")
FX = os.path.join(OUT, "fixtures")
os.makedirs(FX)
LIVE_CACHE = common.make_live_fetch_cache(os.path.join(FX, "live_fetch_cache"))
results = []
skipped = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print("%s  %s%s" % ("ok  " if ok else "FAIL", name, "" if ok else "  -- %s" % (detail,)))


def skip(name, why):
    skipped.append(name)
    print("skip  %s  -- %s" % (name, why))


def java_setup():
    """(classpath, None) when the Java check can run, else (None, why)."""
    if not JAVA_JARS:
        return None, "GTFS_RT_JAVA_CLASSPATH is not set"
    if not (shutil.which("java") and shutil.which("javac")):
        return None, "java or javac not on PATH"
    classes = os.path.join(OUT, "java_classes")
    os.makedirs(classes)
    p = subprocess.run(["javac", "-cp", JAVA_JARS, "-d", classes, JAVA_SRC], capture_output=True, text=True)
    if p.returncode != 0:
        sys.exit("javac failed on %s:\n%s%s" % (JAVA_SRC, p.stdout, p.stderr))
    return JAVA_JARS + os.pathsep + classes, None


JAVA_CP, JAVA_SKIP = java_setup()


# ------------------------------------------------------------------------------------------------ fixtures
TEMPLATE = """<html><head><title>PATCO | Train Schedules</title></head><body>
<table border='0' width='90%'>
<tr><td> <H2><B>Timetable</H2></B>
<table><tr><td><P><B>Effective 12/1/2025</B></BR>
<img src="x.gif"> <a href="../pdf/PATCO_Timetable_2025-12-01.pdf" target="_blank">PATCO Timetable</a><BR>
<P>Please check below for any special schedules in effect.</td></tr></table>
</td></tr>
<tr><td>
<H2><B>Special Schedule(s)</H2></B>
<UL>
{items}
</UL>
</td></tr>
<tr><td><hr noshade size='1'></td></tr>
<tr><td><P><B>Need assistance?</B> 24/7 Customer Service is available.</p></td></tr>
</table></body></html>"""


def page(name, links):
    p = os.path.join(FX, name + ".html")
    with open(p, "w") as f:
        f.write(TEMPLATE.format(items="\n".join('<LI><A HREF="%s">%s</A>' % (u, t) for u, t in links)))
    return p


def redact(src, dst, rect):
    import fitz
    d = fitz.open(src)
    pg = d[0]
    pg.add_redact_annot(fitz.Rect(*rect), fill=(1, 1, 1))
    pg.apply_redactions(images=fitz.PDF_REDACT_IMAGE_REMOVE, graphics=fitz.PDF_REDACT_LINE_ART_REMOVE_IF_COVERED)
    d.save(dst, garbage=4, deflate=True, no_new_id=True)
    return dst


P1202 = common.web("2026-12-02.pdf")
P1226 = common.web("TW_2026-12-26.pdf")
# WB table: x 0-535, EB table: x 540-1080, both below the title (y > 140); the footnotes stay
EB_PDF = redact(P1202, os.path.join(FX, "2026-12-02_EB.pdf"), (0, 140, 538, 1878))
WB_PDF = redact(P1202, os.path.join(FX, "2026-12-02_WB.pdf"), (540, 140, 1080, 1878))
UNTITLED = redact(P1226, os.path.join(FX, "untitled_TW_2026-12-26.pdf"), (0, 0, 1080, 161))
PARSED_1202 = json.load(open(os.path.join(common.EXPECTED_PARSES, "2026-12-02.json")))
inj = {}
for d_ in ("eastbound", "westbound"):
    q = copy.deepcopy(PARSED_1202)
    q["directions"] = [D for D in q["directions"] if D["direction"] == d_]
    q["source_file"] = "2026-12-02_%s.pdf" % ("EB" if d_ == "eastbound" else "WB")
    pth = os.path.join(FX, "injected_%s.json" % d_)
    with open(pth, "w") as f:
        json.dump(q, f, indent=1)
    inj[R + "2026-12-02_%s.pdf" % ("EB" if d_ == "eastbound" else "WB")] = pth
INJ = os.path.join(FX, "injected_parses.json")
with open(INJ, "w") as f:
    json.dump(inj, f, indent=1, sort_keys=True)


def files_map(name, m):
    p = os.path.join(FX, name + ".files_map.json")
    with open(p, "w") as f:
        json.dump(m, f, indent=1, sort_keys=True)
    return p


# ------------------------------------------------------------------------------------------------ runner
def hourly(name, args, now, fetched_at=None, base=None, keep=False):
    """Run patco_hourly.py --offline; base: reuse that case's state/out dirs (successive hourly runs)."""
    d = base or os.path.join(OUT, name)
    if not keep:
        shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d, exist_ok=True)
    cmd = [PY, "-I", HOURLY, "--offline", "--state-dir", os.path.join(d, "state"), "--out-dir", os.path.join(d, "out"),
           "--gtfs", FARES, "--prod-csv-folder", FOLDER, "--now", now,
           "--fetched-at", fetched_at or (now + "-05:00")] + args
    p = subprocess.run(cmd, capture_output=True, text=True, cwd="/")
    with open(os.path.join(OUT, name + ".log"), "w") as f:
        f.write("$ %s\nrc=%d\n%s%s" % (" ".join(cmd), p.returncode, p.stdout, p.stderr))
    o = os.path.join(d, "out")
    r = {"rc": p.returncode, "dir": d, "out": o, "stderr": p.stderr[-2000:],
         "summary": json.load(open(os.path.join(o, "run_summary.json"))),
         "notif": json.load(open(os.path.join(o, "notifications.json")))}
    pb = os.path.join(o, "site/patco/realtime.pb")
    r["pb"] = pb if os.path.exists(pb) else None
    r["feed"] = None
    if r["pb"]:
        m = rt.FeedMessage()
        m.ParseFromString(open(pb, "rb").read())
        r["feed"] = m
    return r


def alerts_of(m):
    out = {}
    for e in m.entity:
        if e.HasField("alert"):
            ymd = re.match(r"PATCO_(\d{8})_ALERT_", e.id).group(1)
            txt = " ".join(t.text for t in e.alert.description_text.translation)
            out.setdefault(ymd, []).append((e.id, txt))
    return out


def tu_dates(m):
    c = {}
    for e in m.entity:
        if e.HasField("trip_update"):
            c[e.trip_update.trip.start_date] = c.get(e.trip_update.trip.start_date, 0) + 1
    return c


def tu_set(m):
    return sorted((e.id, e.trip_update.SerializeToString(deterministic=True)) for e in m.entity
                  if e.HasField("trip_update"))


def wording(m):
    """{ymd: 'reflected' | 'plain' | 'BAD'} per alert (each alert must carry exactly one of the two endings)."""
    w = {}
    for ymd, lst in alerts_of(m).items():
        for _, txt in lst:
            refl = bool(REFLECTED_END.search(txt))
            k = "reflected" if refl and PLAIN not in txt else "plain" if PLAIN in txt and not refl else "BAD"
            w[ymd] = k if w.get(ymd) in (None, k) else "BAD"
    return w


def java(pb):
    p = subprocess.run(["java", "-cp", JAVA_CP, "CheckRealtime", pb], capture_output=True, text=True)
    return p.returncode, p.stdout


def file_invariants(tag, r):
    """Checks every published realtime.pb must pass."""
    m = r["feed"]
    if m is None:
        check(tag + ": realtime.pb published", False, r["summary"].get("result"))
        return
    kinds = ["alert" if e.HasField("alert") else "tu" if e.HasField("trip_update") else "other" for e in m.entity]
    ids = [e.id for e in m.entity]
    v = (r["summary"]["steps"].get("validate_combined") or {})
    site = sorted(os.listdir(os.path.dirname(r["pb"])))
    w = wording(m)
    tud = tu_dates(m)
    ok_w = all(k != "BAD" for k in w.values()) and all(k != "reflected" or ymd in tud for ymd, k in w.items())
    check(tag + ": FULL_DATASET, 2.0, timestamp set, alerts first, unique ids, one payload each",
          m.header.incrementality == rt.FeedHeader.FULL_DATASET and m.header.gtfs_realtime_version == "2.0"
          and m.header.timestamp > 0 and kinds == sorted(kinds, key=lambda k: k != "alert") and "other" not in kinds
          and len(ids) == len(set(ids)), (m.header, kinds[:5], len(ids) - len(set(ids))))
    check(tag + ": validator 0 errors on realtime.pb, combined checks clean",
          (v.get("validator") or {}).get("errors") == 0 and v.get("checks") == [], (v.get("validator"), v.get("checks")))
    new = [e.trip_update for e in m.entity
           if e.HasField("trip_update") and e.trip_update.trip.schedule_relationship == rt.TripDescriptor.NEW]
    stus = [s for tu in new for s in tu.stop_time_update]
    check(tag + ": NEW stops are NO_DATA with scheduled times only, NEW trips wheelchair accessible (all GTFS trips are)",
          all(s.schedule_relationship == rt.TripUpdate.StopTimeUpdate.NO_DATA
              and s.arrival.HasField("scheduled_time") and s.departure.HasField("scheduled_time")
              and not s.arrival.HasField("time") and not s.departure.HasField("time") for s in stus)
          and all(tu.vehicle.wheelchair_accessible == rt.VehicleDescriptor.WHEELCHAIR_ACCESSIBLE for tu in new),
          (len(new), len(stus)))
    check(tag + ": per-alert wording rule (reflected only with that date's trip updates in the file)", ok_w, (w, tud))
    check(tag + ": the site dir holds only patco/realtime.pb (no alerts.pb / 4.0.x file)", site == ["realtime.pb"], site)
    if JAVA_CP is None:
        skip(tag + ": Java bindings 0.2.0 decode it", JAVA_SKIP)
        return
    rc, out = java(r["pb"])
    jl = out.splitlines()
    first = jl[0] if jl else ""
    last = jl[-1] if jl else ""
    py_tu = {}
    for e in m.entity:
        if e.HasField("trip_update"):
            k = "%s %s" % (e.trip_update.trip.start_date,
                           rt.TripDescriptor.ScheduleRelationship.Name(e.trip_update.trip.schedule_relationship))
            py_tu[k] = py_tu.get(k, 0) + 1
    exp_tu = "{" + ", ".join("%s=%d" % (k, n) for k, n in sorted(py_tu.items())) + "}"
    na = sum(1 for e in m.entity if e.HasField("alert"))
    check(tag + ": Java bindings 0.2.0 decode it: same entities, alerts, trip updates; unique ids; no unknown fields",
          rc == 0 and ("entities=%d " % len(m.entity)) in first and "incrementality=FULL_DATASET" in first
          and ("timestamp=%d " % m.header.timestamp) in first
          and last == "alerts=%d trip_updates=%s unique_ids=true unknown_field_messages=0" % (na, exp_tu),
          (rc, first, last, exp_tu))


def issue_keys(r):
    return [n["key"] for n in r["notif"]["issues"]]


def decisions(r):
    return (r["summary"]["steps"].get("build") or {}).get("decisions") or []


# ------------------------------------------------------------------------------------------------ A-E
LIVE = ["--page", LIVE_PAGE, "--files-cache", LIVE_CACHE]
LIVE_NOW, LIVE_AT = "2026-12-26T18:19:41", "2026-12-26T18:19:41-05:00"
A = hourly("A_live_run", LIVE, LIVE_NOW, LIVE_AT)
file_invariants("A", A)
check("A live run of 2026-12-26: exit 0, 12-26 and 12-27 reflected with their trip updates, no issue",
      A["rc"] == 0 and wording(A["feed"]) == {"20261226": "reflected", "20261227": "reflected"}
      and set(tu_dates(A["feed"])) == {"20261226", "20261227"} and issue_keys(A) == [],
      (A["rc"], wording(A["feed"]), tu_dates(A["feed"]), issue_keys(A)))
parity = []
for f in A["summary"]["steps"]["parse"]["files"]:
    ref = os.path.join(common.EXPECTED_PARSES, "%s.json" % os.path.splitext(f["file"])[0])
    parity.append((f["file"], f["status"], os.path.exists(ref) and json.load(open(f["parsed"])) == json.load(open(ref))))
check("A parse parity: every PDF parsed in the child process == fixtures/expected_parses/ (same parser, run before)",
      parity and all(x[2] for x in parity), parity)

B = hourly("B_tu_horizon_0", LIVE + ["--tu-horizon-days", "0"], LIVE_NOW, LIVE_AT)
file_invariants("B", B)
d27 = [x for x in decisions(B) if x["service_date"] == "2026-12-27"]
check("B beyond --tu-horizon-days: 12-27 alert plain and no 12-27 trip updates; 12-26 still reflected; exit 0",
      B["rc"] == 0 and wording(B["feed"]) == {"20261226": "reflected", "20261227": "plain"}
      and set(tu_dates(B["feed"])) == {"20261226"} and d27 and "beyond --tu-horizon-days" in d27[0]["published"]
      and d27[0]["alert_wording"] == "not_reflected", (B["rc"], wording(B["feed"]), tu_dates(B["feed"]), d27))

cdir = os.path.join(FX, "files_only_1226")
os.makedirs(cdir)
shutil.copyfile(P1226, os.path.join(cdir, "TW_2026-12-26.pdf"))
C = hourly("C_unfetched_alert_only", ["--page", LIVE_PAGE, "--files-dir", cdir], LIVE_NOW, LIVE_AT)
file_invariants("C", C)
pub27 = [p for p in C["summary"]["steps"]["discovery"]["publish"] if p["service_date"] == "2026-12-27"]
check("C unfetched 12-27 file: discovery alert only (unfetched) -> plain alert, no 12-27 trip updates, 12-26 reflected",
      C["rc"] in (0, 3) and pub27 and pub27[0]["mode"] == "alert_only" and pub27[0]["alert_only_reason"] == "unfetched"
      and wording(C["feed"]) == {"20261226": "reflected", "20261227": "plain"}
      and set(tu_dates(C["feed"])) == {"20261226"}, (C["rc"], pub27, wording(C["feed"]), tu_dates(C["feed"])))

D = hourly("D_tu_build_fails_1227", LIVE + ["--test-fail-trip-updates", "2026-12-27"], LIVE_NOW, LIVE_AT)
file_invariants("D", D)
check("D trip-update build fails for 12-27: exit 3, 12-27 plain without trip updates, 12-26 reflected, issues raised",
      D["rc"] == 3 and wording(D["feed"]) == {"20261226": "reflected", "20261227": "plain"}
      and set(tu_dates(D["feed"])) == {"20261226"} and "patco-hourly:trip_updates_fallback" in issue_keys(D)
      and any("trip_update_build_failed" in n["kinds"] for n in D["notif"]["issues"]),
      (D["rc"], wording(D["feed"]), tu_dates(D["feed"]), issue_keys(D)))

E = hourly("E_tu_part_unreadable", LIVE + ["--test-break-trip-updates"], LIVE_NOW, LIVE_AT)
file_invariants("E", E)
check("E trip-updates part unreadable: exit 3, alerts only, every alert plain, fallback issue",
      E["rc"] == 3 and wording(E["feed"]) == {"20261226": "plain", "20261227": "plain"} and tu_dates(E["feed"]) == {}
      and "patco-hourly:trip_updates_fallback" in issue_keys(E),
      (E["rc"], wording(E["feed"]), tu_dates(E["feed"]), issue_keys(E)))

# ------------------------------------------------------------------------------------------------ F-H split pair
SPLIT_NOW = "2026-12-01T18:00:00"
pg_split = page("split_1202", [(R + "2026-12-02_EB.pdf", "Wednesday, December 2, 2026 | Eastbound"),
                               (R + "2026-12-02_WB.pdf", "Wednesday, December 2, 2026 | Westbound")])
fm_split = files_map("split_1202", {R + "2026-12-02_EB.pdf": EB_PDF, R + "2026-12-02_WB.pdf": WB_PDF})
F_ = hourly("F_split_pair_injected", ["--page", pg_split, "--files-map", fm_split, "--test-parses", INJ], SPLIT_NOW)
pg_one = page("one_1202", [(R + "2026-12-02.pdf", "Wednesday, December 2, 2026")])
G = hourly("G_two_direction_reference", ["--page", pg_one, "--files-map", files_map("one_1202", {R + "2026-12-02.pdf":
                                                                                             P1202})], SPLIT_NOW)
H = hourly("H_split_pair_real_parser", ["--page", pg_split, "--files-map", fm_split], SPLIT_NOW)
for tag, r in (("F", F_), ("G", G), ("H", H)):
    file_invariants(tag, r)
grp = [p["group_status"] for p in F_["summary"]["steps"]["discovery"]["publish"]]
dF = decisions(F_)
check("F split pair: discovery split_by_direction (both pdf), the builder makes ONE decision with trip updates",
      grp == ["split_by_direction"] * 2 and len(dF) == 1 and dF[0]["mode"] == "trip_updates"
      and dF[0]["file"] == "2026-12-02_WB.pdf + 2026-12-02_EB.pdf" and F_["rc"] == 0, (grp, dF, F_["rc"]))
gp = G["summary"]["steps"]["parse"]["files"]
check("G two-direction 12-02 PDF: child parse == fixtures/expected_parses/2026-12-02.json; trip updates published",
      gp and json.load(open(gp[0]["parsed"])) == PARSED_1202 and G["rc"] == 0 and set(tu_dates(G["feed"])) ==
      {"20261202"}, (gp, G["rc"], tu_dates(G["feed"])))
check("F split pair trip updates == the two-direction PDF's (same ids, same bytes); alert reflected",
      tu_set(F_["feed"]) == tu_set(G["feed"]) and len(tu_set(G["feed"])) > 0 and wording(F_["feed"]) ==
      {"20261202": "reflected"}, (len(tu_set(F_["feed"])), len(tu_set(G["feed"])), wording(F_["feed"])))
hp = H["summary"]["steps"]["parse"]["files"]
dH = decisions(H)
check("H split pair with the REAL parser (one-direction PDFs): parser v3 marks each 'only found directions' -> "
      "confidence fail -> alert only, plain wording, no trip updates, an issue (a known parser limitation)",
      [x["confidence"] for x in hp] == ["fail", "fail"] and tu_dates(H["feed"]) == {}
      and wording(H["feed"]) == {"20261202": "plain"} and len(dH) == 1 and issue_keys(H),
      ([(x["file"], x["confidence"], x["agree"]) for x in hp], [(x["mode"], x["published"]) for x in dH], issue_keys(H)))

# ------------------------------------------------------------------------------------------------ I-K date rule
DATE_NOW = "2026-12-25T18:00:00"
u29 = R + "TW_2026-12-29.pdf"
I_ = hourly("I_title_and_link_agree_filename_differs",
            ["--page", page("date_agree", [(u29, "Saturday, December 26, 2026")]),
             "--files-map", files_map("date_agree", {u29: P1226})], DATE_NOW)
Iref = hourly("I_reference_normal_name", ["--page", page("date_ref", [(R + "TW_2026-12-26.pdf",
                                                                       "Saturday, December 26, 2026")]),
                                          "--files-map", files_map("date_ref", {R + "TW_2026-12-26.pdf": P1226})],
              DATE_NOW)
J = hourly("J_no_two_agree", ["--page", page("date_conflict", [(u29, "Monday, December 28, 2026")]),
                              "--files-map", files_map("date_conflict", {u29: P1226})], DATE_NOW)
u26 = R + "TW_2026-12-26.pdf"
K = hourly("K_filename_only", ["--page", page("date_filename_only", [(u26, "Special Schedule")]),
                               "--files-map", files_map("date_filename_only", {u26: UNTITLED})], DATE_NOW)
for tag, r in (("I", I_), ("Iref", Iref), ("J", J), ("K", K)):
    file_invariants(tag, r)
pI = I_["summary"]["steps"]["discovery"]["publish"]
dI = decisions(I_)
check("I title 12/26 + link text Dec 26 vs file name 12-29: decided 2026-12-26 (two agree), trip updates on 12-26, "
      "reflected; == the same PDF under its own name",
      [(p["service_date"], p["mode"]) for p in pI] == [("2026-12-26", "pdf")] and dI and
      dI[0]["service_date"] == "2026-12-26" and dI[0]["mode"] == "trip_updates" and
      set(tu_dates(I_["feed"])) == {"20261226"} and wording(I_["feed"]) == {"20261226": "reflected"} and
      tu_set(I_["feed"]) == tu_set(Iref["feed"]),
      ([(p["service_date"], p["mode"], p["date_status"]) for p in pI], [(x["service_date"], x["mode"], x["date_rule"],
                                                                         x["published"]) for x in dI],
       tu_dates(I_["feed"]), len(tu_set(I_["feed"])), len(tu_set(Iref["feed"]))))
pJ = J["summary"]["steps"]["discovery"]["publish"]
check("J title 12/26, file name 12-29, link text Dec 28 (no two agree): alert only on the link-text date 12-28, "
      "plain, no trip updates, an issue",
      [(p["service_date"], p["mode"]) for p in pJ] == [("2026-12-28", "alert_only")] and
      wording(J["feed"]) == {"20261228": "plain"} and tu_dates(J["feed"]) == {} and issue_keys(J),
      ([(p["service_date"], p["mode"], p["date_status"], p["alert_only_reason"]) for p in pJ], wording(J["feed"]),
       issue_keys(J)))
iK = K["summary"]["steps"]["discovery"]["items"]
check("K date only in the file name (no title date, link text 'Special Schedule'): undated -> nothing published "
      "for it (empty FULL_DATASET), an issue",
      K["summary"]["steps"]["discovery"]["publish"] == [] and len(K["feed"].entity) == 0 and issue_keys(K)
      and K["rc"] == 0, ([(x["service_date"], x["status"]) for x in iK], len(K["feed"].entity), issue_keys(K),
                         K["rc"]))

# ------------------------------------------------------------------------------------------------ L timestamps
LD = os.path.join(OUT, "L_timestamps")
seq = []
for i, (now, desc) in enumerate((("2026-12-26T18:19:41", "first run"),
                                 ("2026-12-26T19:19:41", "an hour later, same inputs"),
                                 ("2026-12-27T01:00:00", "after 12-26 ended (12-26 alert + trip updates expired)"),
                                 ("2026-12-26T20:00:00", "clock went backwards, content differs again"),
                                 ("2026-12-26T21:00:00", "same content as the previous run"))):
    r = hourly("L%d" % i, LIVE, now, now + "-05:00", base=LD, keep=i > 0)
    pub = r["summary"].get("published") or {}
    seq.append({"now": now, "desc": desc, "rc": r["rc"], "ts": r["feed"].header.timestamp if r["feed"] else None,
                "sha": pub.get("sha256"), "rewritten": pub.get("file_rewritten"),
                "changed": pub.get("content_changed"), "now_ts": int(dt.datetime.fromisoformat(now + "-05:00")
                                                                    .timestamp())})
ts = [x["ts"] for x in seq]
check("L1 unchanged content an hour later: heartbeat, timestamp = the new run's time, content_changed false",
      ts[1] == seq[1]["now_ts"] and ts[1] > ts[0] and seq[1]["rewritten"] is True and seq[1]["changed"] is False,
      seq[:2])
check("L2 content changed: timestamp = the new run's time (> previous)",
      seq[2]["sha"] != seq[1]["sha"] and ts[2] == seq[2]["now_ts"] and ts[2] > ts[1], seq[1:3])
check("L3 content changed while --now went backwards: timestamp = previous + 1 (strictly increasing)",
      seq[3]["sha"] != seq[2]["sha"] and ts[3] == ts[2] + 1, seq[2:4])
check("L4 same content again, --now still behind: timestamp = previous + 1, content_changed false",
      ts[4] == ts[3] + 1 and seq[4]["changed"] is False, seq[3:5])
shutil.rmtree(os.path.join(LD, "state"))   # state lost (e.g. cache miss): the published file seeds the rule
r = hourly("L5", LIVE, "2026-12-26T22:00:00", "2026-12-26T22:00:00-05:00", base=LD, keep=True)
check("L5 state dir lost, --now behind: the published file's timestamp + 1 (seeded from --prev-feed)",
      r["feed"].header.timestamp == ts[4] + 1, (r["feed"].header.timestamp, ts[4]))
with open(os.path.join(OUT, "L_timestamps.json"), "w") as f:
    json.dump(seq, f, indent=1)

# ------------------------------------------------------------------------------------------------ M determinism
M1 = hourly("M1", LIVE, LIVE_NOW, LIVE_AT)
M2 = hourly("M2", LIVE, LIVE_NOW, LIVE_AT)


def norm(path, root):
    return open(path, "rb").read().replace(root.encode(), b"<ROOT>")


same = {f: norm(os.path.join(M1["out"], f), M1["dir"]) == norm(os.path.join(M2["out"], f), M2["dir"])
        for f in ("site/patco/realtime.pb", "notifications.json", "run_summary.json", "run_summary.md")}
check("M determinism: two fresh runs, same inputs -> byte-identical realtime.pb, notifications, summaries",
      all(same.values()) and open(M1["pb"], "rb").read() == open(A["pb"], "rb").read(), same)

# ------------------------------------------------------------------------------------------------ N not authoritative
bad = os.path.join(FX, "not_authoritative.html")
with open(bad, "w") as f:
    f.write("<html><body><p>Service unavailable</p></body></html>")
before = hashlib.sha256(open(os.path.join(LD, "out/site/patco/realtime.pb"), "rb").read()).hexdigest()
N = hourly("N", ["--page", bad], "2026-12-26T23:00:00", base=LD, keep=True)
after = hashlib.sha256(open(os.path.join(LD, "out/site/patco/realtime.pb"), "rb").read()).hexdigest()
check("N page not authoritative: exit 2, previous realtime.pb untouched",
      N["rc"] == 2 and before == after, (N["rc"], N["summary"].get("result")))

# ------------------------------------------------------------------------------------------------ report
facts = {}
for tag, r in (("A", A), ("B", B), ("C", C), ("D", D), ("E", E), ("F", F_), ("G", G), ("H", H), ("I", I_),
               ("Iref", Iref), ("J", J), ("K", K), ("N", N)):
    facts[tag] = {"rc": r["rc"], "result": r["summary"].get("result"),
                  "alerts": {k: [t for _, t in v] for k, v in alerts_of(r["feed"]).items()} if r["feed"] else None,
                  "trip_updates_by_date": tu_dates(r["feed"]) if r["feed"] else None,
                  "issues": [(n["key"], n["title"]) for n in r["notif"]["issues"]],
                  "decisions": [(x["service_date"], x["file"], x["mode"], x["published"], x.get("date_rule"),
                                 x.get("alert_wording")) for x in decisions(r)],
                  "publish": [(p["service_date"], p["url"], p["mode"], p.get("alert_only_reason"), p["date_status"],
                               p["group_status"]) for p in r["summary"]["steps"]["discovery"]["publish"]]}
with open(os.path.join(OUT, "facts.json"), "w") as f:
    json.dump(facts, f, indent=1, sort_keys=True)
n_ok = sum(1 for _, ok, _ in results if ok)
print("\n%d ok, %d FAIL%s" % (n_ok, len(results) - n_ok,
                              ", %d skipped (%s)" % (len(skipped), JAVA_SKIP) if skipped else ""))
sys.exit(0 if n_ok == len(results) else 1)
