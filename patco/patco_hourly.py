#!/usr/bin/env python3
"""patco_hourly.py - one deterministic run of the hourly PATCO special-schedule job (publishes realtime.pb).

    discovery (patco_discover / patco_discover_fetch)
      -> parse every PDF that may give trip updates with parser v3 (3 readers + agreement), each in a child
         process (python -I, CPU / memory / file-size limits, wall timeout); parses are cached by PDF sha256
      -> build (patco_build_feed.py --discovery-result --policy owner --reflected-text --plain-alerts)
      -> validate the parts (patco_validate_feed.py) and the per-alert wording rule
      -> combine into ONE file, realtime.pb (patco_combine_feeds.py: FULL_DATASET, alerts first, unique ids, one
         header.timestamp that strictly increases on every run that publishes: the time of the run, a heartbeat)
      -> validate realtime.pb again (split back into its two parts) -> publish <out>/site/patco/realtime.pb
      -> notifications.json (what the workflow turns into GitHub issues, deduplicated by key) + run_summary.json/.md

No LLM, no network unless --live. Same inputs (page, files, state, --now) -> byte-identical outputs.

usage:
  python -I patco_hourly.py --state-dir DIR --out-dir DIR --gtfs RAILME_GTFS_DIR --prod-csv-folder NAME
        (--live | --offline --page SAVED_SCHEDULES_ASP [--files-map URL2PATH.json] [--files-dir DIR]
                                                     [--files-cache FETCH_CACHE_DIR] [--fetched-at ISO])
        [--now ISO] [--feed-data-folder NAME] [--page-url URL] [--horizon-days 7] [--tu-horizon-days 7]
        [--prev-feed PUBLISHED_realtime.pb] [--suppress-file URLS.json]
  python -I patco_hourly.py --parse-child PDF OUT_JSON --today YYYY-MM-DD      (internal)

  --gtfs / --prod-csv-folder  the RailMe static GTFS folder the app uses and its prodCsvFolder name (the NEW trips'
                              stops and the DELETED trip_ids come from it); --feed-data-folder: the prodCsvFolder
                              feedData.json names right now (default: the same; a mismatch blocks trip updates)
  --offline   no network: the page from --page; files from --files-map (JSON {url: local path}), --files-dir (match by
              file name) and/or --files-cache (a fetch-layer cache dir: file_index.json + files/<sha256>/body.bin; it
              is copied, never written). A listed file with no local copy is "unfetched" -> alert only, no crash.
  --live      patco_discover_fetch.run (polite, https-first, conditional GETs, generic User-Agent)
  --now       America/New_York time of the run (tests); default: the real time. Offline, --fetched-at defaults to it.
  --prev-feed the file currently published (default: <out>/site/patco/realtime.pb); its header.timestamp and content
              hash seed the timestamp rule, so the rule survives a lost state dir.
  --horizon-days  alerts for service dates today-1 .. today+N (builder), and discovery's carry window: a file
              published last run for today .. today+N that the page no longer lists in its special section is
              carried (still published, with an issue; details in docs/DISCOVERY.md). N >= 0 (a negative value is
              refused; 0 is used as given, never replaced by the default 7).
  --tu-horizon-days  trip updates for service dates today-1 .. today+N (builder; default 7, like the
              default --horizon-days); later dates get alerts only
  --suppress-file  owner override, optional: a JSON list of URLs (e.g. ["https://www.ridepatco.org/schedules/
              TW_2026-12-27.pdf"]), compared with patco_discover.norm_url (the http/https, www. and %-encoding forms of
              a URL match). A suppressed URL is treated as not listed anywhere: never fetched, never carried, never
              published (info note "suppressed by the owner"). This is how the owner stops a carried file, e.g. a
              cancelled special that PATCO still links in a news note (issue page:section_changed).
              The file is UTF-8 (a byte-order mark is accepted). If it is not a JSON list of strings, or an entry
              holds a lone surrogate escape ("\\udc80": valid JSON, but not text), the issue
              patco-hourly:suppress_file_invalid opens; if the path does not exist, patco-hourly:suppress_file_missing.
              In both cases the run goes on with the LAST VALID list (state-dir/suppress_last_valid.json; none saved
              yet = nothing suppressed), so a typo neither freezes the feed nor publishes the suppressed specials
              again, and an invalid list is never saved as the last valid one. To suppress nothing, write [].
              Entries that match nothing get feedback from discovery (issue supbad:<sha> for an entry that is not an
              absolute http(s) URL; supnone:<url> as info, or as an issue when the entry differs only in letter case
              from a linked file or while a file is carried).
              The suppress file takes effect on the first run whose page is understood (on a run that is not
              understood nothing is published or withdrawn: exit 2).

Exit codes:
  0  published (alerts + trip updates). Alert-only dates that the owner rule itself decides (e.g. uncertain block
     boundaries) still exit 0, with their own notification.
  3  published with a fallback: some or all trip updates are withheld because of an error, and the alerts concerned
     say "not reflected in RailMe". Causes: the trip-update build or part failed (also a full build that failed and
     was redone as alerts only), the builder failed on a PDF, the validator rejected a date, or feedData names a
     different RailMe folder while at least one decision would have had trip updates. That last point is decided by
     a probe build with the folder gate open (work/build_folder_probe, never published); a folder mismatch with
     nothing to withhold is only an info entry (feed_data_folder_differs) and exits 0.
  2  nothing published: the previous <out>/site/patco/realtime.pb is left exactly as it was. Causes: discovery is
     not authoritative, the builder refuses (or fails and its alerts-only rebuild fails too), the alerts or
     realtime.pb fail validation, the combine step fails, the site directory holds unexpected files, or a step raises
     an exception. An exception in any step is caught: notifications.json gets the issue
     patco-hourly:<step>_crashed (exception + traceback tail), and run_summary.json/.md are still written.
  1  an exception raised before the run's context exists is re-raised (no notifications.json, no run summary).

Discovery is not authoritative only when the page itself is not understood (fetch failed, truncated, no special
heading, dated items without links, pointer-only, heading without items; docs/DISCOVERY.md). An emptied list
(<UL></UL>) reads like "None at this time." (ok_empty), and a special section that lists only dated lines without a
link, each for a date that has a tracked file, is understood (ok_unlinked_only). A file published before that the
page no longer lists is normally CARRIED (still published, with an issue such as wd:<url>, nolink:<sha12> or
page:section_changed) instead of freezing the whole feed; docs/DISCOVERY.md has the exceptions and when a carry ends.
A cached parse that cannot be read as a parse (not JSON, not a JSON object) is deleted and the PDF parsed again.

State dir: discovery/ (fetch-layer state + cache), parses/ (parse cache), parse_work/, realtime_state.json (last
published hash + timestamp), notifications_state.json (first/last seen per issue key), suppress_last_valid.json.
Out dir: site/patco/realtime.pb (the ONLY file to publish), notifications.json, run_summary.json, run_summary.md,
work/ (this run's intermediate files: builder output, validation logs; never published).
Every downloaded or archived file is data: never executed; PDFs are opened only in child processes (the parser, and
the fetch layer's metadata reader).
notifications.json: every title and body is passed through no_marker ("<!--" and "-->" written as "&lt;!--" /
"--&gt;"), so text copied from PATCO's page or a PDF can never carry the hosting workflow's issue marker
"<!-- patco-key: KEY -->" (the workflow writes that marker itself, after the body).
"""
import argparse
import contextlib
import datetime as dt
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
TZ = ZoneInfo("America/New_York")
PAGE_URL = "https://www.ridepatco.org/schedules/schedules.asp"
PARSER_FILES = ("patco_pdf_parse_v3.py", "v3_grid_plumber.py", "v3_grid_layout.py", "patco_pdf_agree_v3.py")
# The two alert endings (patco_build_feed.alert_text). REFLECTED_END: the alert of a date whose trip updates are in
# the same file ends right after "special schedule" (owner decision 2026-12-27: it makes no claim about what RailMe
# shows, because 4.0.x reads the same feed and ignores the trip updates). Every other alert says NOT_REFLECTED.
REFLECTED_END = re.compile(r"PATCO is operating on a special schedule(?: for (?:WESTBOUND|EASTBOUND) trains)?\.$")
NOT_REFLECTED = "not reflected in RailMe"
PARSE_CPU_S, PARSE_WALL_S, PARSE_AS_BYTES, PARSE_FSIZE_BYTES = 120, 300, 4 * 1024 ** 3, 256 * 1024 ** 2
VERSION = "patco-hourly-1"


# ====================================================================================== parse child (isolated)
def parse_child(pdf, out_json, today):
    """Runs in the child process, for one PDF: parser v3, the two independent grid readers, then the agreement check
    and the typo rule (patco_pdf_agree_v3). Writes the parse JSON (builder format) to out_json."""
    import importlib.util

    def load(name):
        spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, name + ".py"))
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m
    P, GP, GL, A = (load(n[:-3]) for n in PARSER_FILES)
    A._FAMILY = P.hue_family
    raw = P.parse_pdf(pdf, today=dt.date.fromisoformat(today), pixel_check=True)
    gm = raw.pop("_grid")
    txt = os.path.join(os.path.dirname(pdf), "layout_txt")
    gp = GP.extract(pdf)
    gl = GL.extract(pdf, txt)
    gl["txt"] = os.path.relpath(gl["txt"], txt)
    # round-trip the grids (sort_keys) and the raw parse through JSON, as patco_pdf_agree_v3's batch mode reads them
    # from files, so both paths give the same result
    rj = lambda o, sk: json.loads(json.dumps(o, sort_keys=sk))  # noqa: E731
    gm, gp, gl, raw = rj(gm, True), rj(gp, True), rj(gl, True), rj(raw, False)
    ag = A.compare(gm, gp, gl)
    res = A.apply_rule(raw, ag, P, gm)
    tmp = out_json + ".tmp"
    with open(tmp, "w") as f:
        f.write(json.dumps(res, indent=1))
    os.replace(tmp, out_json)


def _limits():
    import resource
    for lim, v in ((resource.RLIMIT_CPU, PARSE_CPU_S), (resource.RLIMIT_AS, PARSE_AS_BYTES),
                   (resource.RLIMIT_FSIZE, PARSE_FSIZE_BYTES)):
        try:
            resource.setrlimit(lim, (v, v))
        except (ValueError, OSError):
            pass   # e.g. RLIMIT_AS is not settable on macOS; the CPU limit and the wall timeout still apply


def parser_code_hash():
    h = hashlib.sha256()
    for n in PARSER_FILES:
        with open(os.path.join(HERE, n), "rb") as f:
            h.update(n.encode() + b"\0" + f.read())
    return h.hexdigest()


def safe_basename(url):
    sys.path.insert(0, HERE)
    import patco_discover as P
    b = re.sub(r"[^A-Za-z0-9._-]+", "_", P.filename_of(url)).strip("._") or "file"
    return b if b.lower().endswith(".pdf") else b + ".pdf"


def parse_pdf(entry, state_dir, today, code_hash):
    """Parse one discovery publish entry's cached PDF. Cache key: sha256 of the PDF, the listed file name (the parser
    reads a date from it), the parser's 'today' and the parser code. Returns a dict for the summary."""
    sha, src = entry.get("sha256"), entry.get("local_path")
    base = safe_basename(entry["url"])
    rec = {"url": entry["url"], "sha256": sha, "file": base}
    if not sha or not src or not os.path.exists(src):
        return dict(rec, status="no_local_file", parsed=None)
    key = hashlib.sha256(("%s|%s|%s|%s" % (sha, base, today, code_hash)).encode()).hexdigest()[:32]
    cache = os.path.join(state_dir, "parses", key + ".json")
    rec["cache_key"] = key
    if os.path.exists(cache):
        try:
            return dict(rec, status="cached", parsed=cache, **_parse_brief(cache))
        except (ValueError, TypeError, AttributeError, KeyError, OSError) as ex:
            # a cache file that is not a readable parse (e.g. valid JSON but not an object) is dropped and the PDF
            # parsed again, instead of crashing this run and every later one
            rec["cache_rejected"] = "%s: %s" % (type(ex).__name__, str(ex)[:200])
            os.remove(cache)
    work = os.path.join(state_dir, "parse_work", sha)
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work)
    pdf = os.path.join(work, base)
    shutil.copyfile(src, pdf)
    with open(pdf, "rb") as f:
        if hashlib.sha256(f.read()).hexdigest() != sha:
            return dict(rec, status="failed", error="cached bytes do not match sha256", parsed=None)
    out = os.path.join(work, "parse.json")
    try:
        p = subprocess.run([sys.executable, "-I", os.path.abspath(__file__), "--parse-child", pdf, out,
                            "--today", today], capture_output=True, timeout=PARSE_WALL_S, preexec_fn=_limits,
                           cwd="/")
    except subprocess.TimeoutExpired:
        return dict(rec, status="failed", error="timeout after %d s" % PARSE_WALL_S, parsed=None)
    if p.returncode != 0 or not os.path.exists(out):
        return dict(rec, status="failed", parsed=None, error="exit %d: %s" % (
            p.returncode, p.stderr.decode(errors="replace").strip().splitlines()[-1:] or ""))
    try:
        if not isinstance(json.load(open(out)), dict):
            return dict(rec, status="failed", error="child wrote JSON that is not an object", parsed=None)
    except ValueError:
        return dict(rec, status="failed", error="child wrote invalid JSON", parsed=None)
    os.makedirs(os.path.dirname(cache), exist_ok=True)
    shutil.copyfile(out, cache + ".tmp")
    os.replace(cache + ".tmp", cache)
    return dict(rec, status="parsed", parsed=cache, **_parse_brief(cache))


def _parse_brief(path):
    """Summary fields of a parse JSON; ValueError when the file is not a parse (not a JSON object)."""
    p = json.load(open(path))
    if not isinstance(p, dict):
        raise ValueError("parse JSON is a %s, not an object" % type(p).__name__)
    ag = p.get("agreement") if isinstance(p.get("agreement"), dict) else {}
    dirs = p.get("directions") if isinstance(p.get("directions"), list) else []
    return {"title": p.get("title"), "confidence": p.get("confidence"), "agree": ag.get("agree"),
            "disagreements": ag.get("disagreement_count"), "human_check": p.get("human_check"),
            "tables": [(d.get("direction"), len(d.get("trips") or [])) for d in dirs if isinstance(d, dict)]}


# ====================================================================================== discovery
def discovery_offline(a, disc_dir, fetched_at):
    """The fetch layer's run() without the network: files come from --files-map / --files-dir / --files-cache."""
    sys.path.insert(0, HERE)
    import patco_discover as P
    import patco_discover_fetch as F
    os.makedirs(disc_dir, exist_ok=True)
    cache = F.Cache(disc_dir)
    sp = os.path.join(disc_dir, "discover_state.json")
    prev = json.load(open(sp)) if os.path.exists(sp) else None
    seed = F.DEFAULT_KNOWN
    known = sorted(set(h.lower() for h in seed) | set((prev or {}).get("known_hosts") or []))
    html = open(a.page, "rb").read()
    today = fetched_at.astimezone(TZ).date()
    suppress = list(getattr(a, "suppress_urls", None) or [])
    # tracked files linked only outside the special section(s) are candidates too (as in the live fetch layer)
    urls, tt = P.candidate_urls(html, a.page_url, prev, today, a.horizon_days, suppress)
    fmap = {}
    if a.files_map:
        for u, pth in json.load(open(a.files_map)).items():
            fmap[P.url_key(u)] = pth
    by_name = {}
    if a.files_dir:
        for fn in sorted(os.listdir(a.files_dir)):
            if os.path.isfile(os.path.join(a.files_dir, fn)):
                by_name[fn] = os.path.join(a.files_dir, fn)
    ext = F.Cache(a.files_cache) if a.files_cache else None   # read only: we never save() it
    files, sources = {}, {}
    for u in tt + [x for x in urls if x not in tt]:
        k = P.url_key(u)
        path = fmap.get(k) or next((v for kk, v in fmap.items() if P.norm_url(kk) == P.norm_url(k)), None) \
            or by_name.get(P.filename_of(u))
        rec = None
        if path and os.path.exists(path):
            b = open(path, "rb").read()
            sha = hashlib.sha256(b).hexdigest()
            dst = cache.path(sha)
            if not os.path.exists(dst):
                with open(dst, "wb") as f:
                    f.write(b)
            old = cache.get(k)
            rec = {"url": k, "fetched_at": fetched_at.isoformat(), "status": 200, "final_url": k,
                   "content_type": None, "hops": [], "error": None, "attempts": [], "http_fallback": False,
                   "sha256": sha, "bytes": len(b), "kind": F.sniff(b), "etag": None, "last_modified": None,
                   "offline_source": os.path.abspath(path)}
            if old and old.get("sha256") == sha and F.meta_usable(old.get("meta")):
                rec["meta"] = old["meta"]
            elif rec["kind"] == "pdf":
                rec["meta"] = F.pdf_meta(dst)
            sources[k] = "files_map" if (fmap.get(k) or path in fmap.values()) else "files_dir"
        elif ext is not None and ext.get(k):
            er = dict(ext.get(k))
            if er.get("sha256") and os.path.exists(ext.file_path(er["sha256"])):
                dst = cache.path(er["sha256"])
                if not os.path.exists(dst):
                    shutil.copyfile(ext.file_path(er["sha256"]), dst)
                if er.get("kind") == "pdf" and not F.meta_usable(er.get("meta")):
                    er["meta"] = F.pdf_meta(dst)
            rec = er
            sources[k] = "files_cache"
        if rec is not None:
            cache.idx[k] = rec
            files[u] = F.files_entry(rec, cache)
        else:
            cache.idx.pop(k, None)   # offline: a file not supplied this run is "unfetched" (alert only)
            sources[k] = "missing"
    cache.save()
    for k in F.add_tracked_from_cache(files, cache, prev, today, a.horizon_days):
        sources[k] = "tracked_from_cache"     # a tracked file gone from the page: its last cached record
    reg = []
    for u in tt:
        reg += files.get(u, {}).get("page_text_sha") or []
    cfg = {"known_hosts": seed, "regular_page_text_sha": sorted(set(reg)),
           # keep raising base_timetable_changed while the page's timetable is newer than the RailMe folder in use,
           # and new_host while the host is not in the configured list (not one-shot issues)
           "static_folder": a.feed_data_folder or a.prod_csv_folder, "sticky_new_hosts": True,
           "require_html_end": True,   # a page cut short is not authoritative
           "horizon_days": a.horizon_days, "suppress_urls": suppress}
    res = P.discover(html, a.page_url, fetched_at, files, prev, cfg)
    res["requests_this_run"] = 0
    with open(sp, "w") as fh:
        json.dump(res["state"], fh, indent=1, sort_keys=True)
    out = os.path.join(disc_dir, "discover_result.json")
    with open(out, "w") as fh:
        json.dump(res, fh, indent=1, sort_keys=True)
    return res, {"candidates": len(urls), "timetable_links": tt, "file_sources": dict(sorted(sources.items())),
                 "known_hosts": known}


def discovery_live(a, disc_dir):
    sys.path.insert(0, HERE)
    import patco_discover_fetch as F
    ns = argparse.Namespace(state_dir=disc_dir, page_url=a.page_url, offline_page=None, fetched_at=None,
                            no_file_fetch=False, cache_only=False, known_hosts=None, out=None,
                            static_folder=a.feed_data_folder or a.prod_csv_folder, sticky_new_hosts=True,
                            require_html_end=True, horizon_days=a.horizon_days,
                            suppress_urls=list(getattr(a, "suppress_urls", None) or []))
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        F.run(ns)
    res = json.load(open(os.path.join(disc_dir, "discover_result.json")))
    return res, {"requests": res.get("requests_this_run"), "fetch_layer_stdout": buf.getvalue()[-2000:]}


# ====================================================================================== feeds
def _rt():
    from google.transit import gtfs_realtime_pb2 as rt
    return rt


def load_feed(path):
    rt = _rt()
    m = rt.FeedMessage()
    with open(path, "rb") as f:
        m.ParseFromString(f.read())
    return m


def split_feed(path, alerts_out, tu_out):
    """realtime.pb -> its alerts part and its trip-updates part (same header), so that patco_validate_feed.py checks
    exactly the published bytes."""
    rt = _rt()
    m = load_feed(path)
    a, t = rt.FeedMessage(), rt.FeedMessage()
    a.header.CopyFrom(m.header)
    t.header.CopyFrom(m.header)
    for e in m.entity:
        (a if e.HasField("alert") else t).entity.add().CopyFrom(e)
    for msg, p in ((a, alerts_out), (t, tu_out)):
        with open(p, "wb") as f:
            f.write(msg.SerializeToString(deterministic=True))
    return len(a.entity), len(t.entity)


def alert_dates(e):
    m = re.match(r"PATCO_(\d{8})_ALERT_", e.id)
    return m.group(1) if m else None


def tu_date(e):
    """The date (YYYYMMDD) of the special a trip update comes from, named in its entity id (see rejected_dates). Not
    its start_date: a train printed before 1:00 on the Sunday the clocks go back is on Saturday's service day."""
    m = _TU_DATE_RX.match(e.id)
    return m.group(1) if m else None


def wording_check(alert_feed, tu_feed):
    """The per-alert wording rule: an alert may leave out NOT_REFLECTED (the REFLECTED_END ending) only if trip updates
    of its date are in the same file; every alert has exactly one of the two endings."""
    tu_dates = {tu_date(e) for e in tu_feed.entity if e.HasField("trip_update")}
    probs, per = [], []
    for e in alert_feed.entity:
        if not e.HasField("alert"):
            continue
        txt = " ".join(t.text for t in e.alert.description_text.translation)
        ymd = alert_dates(e)
        refl, plain = bool(REFLECTED_END.search(txt)), NOT_REFLECTED in txt
        per.append({"entity_id": e.id, "date": ymd, "wording": "reflected" if refl else "not_reflected" if plain
                    else "unknown", "trip_updates_for_date": ymd in tu_dates})
        if refl == plain:
            probs.append("alert %s: wording is neither or both of the two endings" % e.id)
        if refl and ymd not in tu_dates:
            probs.append("alert %s does not say %r but the file has no trip updates for %s" % (e.id, NOT_REFLECTED, ymd))
    return probs, per


def run_validator(alerts, tus, gtfs, now_local, pag, log_path):
    cmd = [sys.executable, "-I", os.path.join(HERE, "patco_validate_feed.py"), "--gtfs", gtfs, "--now", now_local,
           "--print-entities", "0"]
    if alerts:
        cmd += ["--alerts", alerts]
    if tus:
        cmd += ["--trip-updates", tus]
    if pag and os.path.exists(pag):
        cmd += ["--printed-as-given", pag]
    p = subprocess.run(cmd, capture_output=True, text=True)
    with open(log_path, "w") as f:
        f.write(p.stdout + p.stderr)
    lines = p.stdout.splitlines()
    er = next((ln for ln in lines if ln.startswith("ERRORS:")), None)
    n = int(er.split()[1]) if er and er.split()[1].isdigit() else None
    errs, all_lines = [], []
    if er:
        i = lines.index(er)
        errs = [ln.strip() for ln in lines[i + 1:i + 21]]
        all_lines = [ln.strip() for ln in lines[i + 1:i + 1 + min(n or 0, 50)]]   # the validator prints <= 50
    return {"rc": p.returncode, "errors": n, "first_errors": errs, "error_lines": all_lines, "log": log_path}


_TU_ERR_RX = re.compile(r"^tu (\S+): ")
_TU_DATE_RX = re.compile(r"^PATCO_(?:SPECIAL_)?(\d{8})_")


def rejected_dates(v):
    """The service dates (YYYY-MM-DD) whose trip updates the validator rejected, when every printed error is a
    'tu <entity id>: ...' line whose entity id names its date (PATCO_YYYYMMDD_DEL_..., PATCO_SPECIAL_YYYYMMDD_...).
    [] when there is no error; None when an error cannot be tied to a date (then all are withheld)."""
    if not v.get("errors"):
        return [] if v.get("errors") == 0 else None
    lines = v.get("error_lines") or []
    if len(lines) < v["errors"]:
        return None
    out = set()
    for ln in lines:
        m = _TU_ERR_RX.match(ln)
        d = _TU_DATE_RX.match(m.group(1)) if m else None
        if d is None:
            return None
        y = d.group(1)
        out.add("%s-%s-%s" % (y[:4], y[4:6], y[6:]))
    return sorted(out)


def site_extra_files(site_root):
    """Every path under the published site directory other than patco/realtime.pb (and the patco directory itself);
    a symlink always counts. The workflow uploads this directory as the whole Pages site."""
    extra = []
    for dp, dns, fns in os.walk(site_root):
        rel = os.path.relpath(dp, site_root)
        for d in dns:
            r = os.path.normpath(os.path.join(rel, d))
            if r != "patco" or os.path.islink(os.path.join(dp, d)):
                extra.append(r + "/")
        for f in fns:
            r = os.path.normpath(os.path.join(rel, f))
            if r != os.path.join("patco", "realtime.pb") or os.path.islink(os.path.join(dp, f)):
                extra.append(r)
    return sorted(extra)


def combined_checks(path, prev_ts, feed_version=None):
    """Checks of the one published file beyond the validator: header, alerts first, unique ids, one payload each, the
    per-alert wording rule. With trip updates, header.feed_version must name the RailMe folder their trip_ids come
    from (RailMe 4.1 must apply them only to that folder; docs/APP_CHANGE.md)."""
    rt = _rt()
    m = load_feed(path)
    probs = []
    h = m.header
    if feed_version and any(e.HasField("trip_update") for e in m.entity) and h.feed_version != feed_version:
        probs.append("header.feed_version %r != RailMe folder %r of the trip updates" % (h.feed_version, feed_version))
    if h.gtfs_realtime_version != "2.0":
        probs.append("gtfs_realtime_version %r" % h.gtfs_realtime_version)
    if h.incrementality != rt.FeedHeader.FULL_DATASET:
        probs.append("not FULL_DATASET")
    if not h.timestamp:
        probs.append("header.timestamp missing")
    if prev_ts and h.timestamp <= prev_ts:
        probs.append("header.timestamp %d <= previous %d" % (h.timestamp, prev_ts))
    ids = [e.id for e in m.entity]
    if len(ids) != len(set(ids)):
        probs.append("duplicate entity ids")
    kinds = []
    for e in m.entity:
        k = [x for x in ("trip_update", "vehicle", "alert") if e.HasField(x)]
        if len(k) != 1:
            probs.append("entity %s has payloads %s" % (e.id, k))
        kinds.append(k[0] if k else None)
    if "alert" in kinds and "trip_update" in kinds and \
            max(i for i, k in enumerate(kinds) if k == "alert") > min(i for i, k in enumerate(kinds) if k == "trip_update"):
        probs.append("alerts are not all before the trip updates")
    wp, per = wording_check(m, m)
    return probs + wp, per, m


def decode_alerts(m):
    rt = _rt()
    out = []
    for e in m.entity:
        if not e.HasField("alert"):
            continue
        a = e.alert
        fmt = lambda ts: dt.datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%d %H:%M")  # noqa: E731
        out.append({"entity_id": e.id,
                    "header": " / ".join(t.text for t in a.header_text.translation),
                    "description": " / ".join(t.text for t in a.description_text.translation),
                    "url": " / ".join(t.text for t in a.url.translation),
                    "active_period": [[fmt(p.start) if p.HasField("start") else None, fmt(p.end)]
                                      for p in a.active_period],
                    "impact_period": [[fmt(p.start), fmt(p.end)] for p in a.impact_period],
                    "informed_entity": [{k: getattr(ie, k) for k in ("agency_id", "route_id", "direction_id")
                                         if ie.HasField(k)} for ie in a.informed_entity],
                    "cause": rt.Alert.Cause.Name(a.cause), "effect": rt.Alert.Effect.Name(a.effect)})
    return out


def tu_counts(m):
    rt = _rt()
    c = {}
    for e in m.entity:
        if e.HasField("trip_update"):
            td = e.trip_update.trip
            k = "%s %s" % (td.start_date, rt.TripDescriptor.ScheduleRelationship.Name(td.schedule_relationship))
            c[k] = c.get(k, 0) + 1
    return dict(sorted(c.items()))


# ====================================================================================== notifications
STAGES = ("discovery", "parse", "build", "publish")


def stage_of_key(k):
    """The pipeline stage that reports a key (used when an entry does not say its stage)."""
    if k.startswith("patco-discovery:"):
        return "discovery"
    if k.startswith("patco-special:"):
        return "build"
    if k.startswith("patco-hourly:parse_failed:"):
        return "parse"
    if k.startswith("patco-hourly:builder_"):
        return "build"
    m = re.match(r"^patco-hourly:(\w+?)_crashed$", k)   # patco-hourly:<step>_crashed
    if m and m.group(1) in STAGES:
        return m.group(1)
    return "publish"


def safe_key(k):
    """Dedupe keys travel through the hidden marker '<!-- patco-key: KEY -->' in the GitHub issue body: whitespace and
    '>' are percent-encoded so that every key survives that round trip."""
    return re.sub(r"[\s>]", lambda m: "%%%02X" % ord(m.group()), k)


def no_marker(text):
    """Issue titles and bodies carry page and PDF text (untrusted). The workflow finds an issue's dedupe key in the
    hidden marker '<!-- patco-key: KEY -->' it appends to the body, so a literal '<!--' or '-->' in that text (a link
    text that fakes a marker) is neutralised here: '<!--' -> '&lt;!--', '-->' -> '--&gt;' (GitHub shows them as
    typed; HTML comments cannot open or close)."""
    if not isinstance(text, str):
        return text
    return text.replace("<!--", "&lt;!--").replace("-->", "--&gt;")


def discovery_notes(res):
    out = []
    for n in res.get("notifications") or []:
        if n.get("severity") != "issue":
            continue
        out.append({"key": "patco-discovery:%s" % n["key"], "severity": "issue", "source": "discovery", "stage": "discovery",
                    "kinds": [n["code"]], "title": "PATCO discovery: %s" % n["code"],
                    "body": n["message"] + ("\nURL: %s" % n["url"] if n.get("url") else "") +
                    ("\nURLs: %s" % ", ".join(n["urls"]) if n.get("urls") else "")})
    return out


def write_notifications(out_dir, state_dir, now, entries, info, ran=STAGES):
    """Dedupe by key (bodies of equal keys are joined), then first/last seen and new / still open / resolved against
    the previous run (what the workflow turns into: open an issue / update it / comment that it is resolved).
    ran = the stages that completed this run. A previous key that is not reported now is 'resolved' only if the stage
    that reports it ran; otherwise (a run that stopped early: page not understood, builder refused, combine failed,
    ...) it is carried forward unchanged (status 'open', carried true), so an issue is never closed, and re-opened as
    a duplicate an hour later, just because one run could not look."""
    by = {}
    for e in entries:
        e = dict(e, key=safe_key(e["key"]), title=no_marker(e.get("title")), body=no_marker(e.get("body") or ""))
        e.setdefault("stage", stage_of_key(e["key"]))
        if e["key"] in by:
            o = by[e["key"]]
            if e["body"] not in o["body"]:
                o["body"] += "\n\n" + e["body"]
            o["kinds"] = sorted(set(o["kinds"]) | set(e["kinds"]))
        else:
            by[e["key"]] = dict(e, kinds=sorted(set(e["kinds"])))
    sp = os.path.join(state_dir, "notifications_state.json")
    prev = json.load(open(sp)) if os.path.exists(sp) else {}
    now_s = now.isoformat()
    cur = {}
    issues = []
    ran = set(ran)
    for k in sorted(by):
        p = prev.get(k)
        cur[k] = {"first_seen": (p or {}).get("first_seen") or now_s, "last_seen": now_s, "title": by[k]["title"],
                  "body": by[k]["body"], "kinds": by[k]["kinds"], "stage": by[k]["stage"],
                  "source": by[k].get("source")}
        issues.append(dict(by[k], first_seen=cur[k]["first_seen"], status="new" if p is None else "open"))
    resolved, carried = [], []
    for k, v in sorted(prev.items()):
        if k in cur:
            continue
        if (v.get("stage") or stage_of_key(k)) in ran:
            resolved.append({"key": k, "title": v.get("title"), "first_seen": v.get("first_seen"), "status": "resolved"})
        else:
            cur[k] = dict(v)
            carried.append(k)
            issues.append({"key": k, "severity": "issue", "source": v.get("source"),
                           "stage": v.get("stage") or stage_of_key(k), "kinds": v.get("kinds") or [],
                           "title": no_marker(v.get("title") or k), "first_seen": v.get("first_seen"), "status": "open",
                           "carried": True, "body": no_marker(v.get("body") or "(reported by an earlier run)") +
                           "\n\n(not re-checked this run: the run stopped before this check; last seen %s)"
                           % v.get("last_seen")})
    issues.sort(key=lambda x: x["key"])
    doc = {"generated_at": now_s, "issues": issues, "resolved": resolved, "info": info,
           "stages_ran": [s for s in STAGES if s in ran], "carried": carried}
    with open(os.path.join(out_dir, "notifications.json"), "w") as f:
        json.dump(doc, f, indent=1, sort_keys=True)
    with open(sp, "w") as f:
        json.dump(cur, f, indent=1, sort_keys=True)
    return doc


# ====================================================================================== main run
def _test_crash(a, step):
    if getattr(a, "test_crash_in", None) == step:
        raise RuntimeError("test hook --test-crash-in %s" % step)


def run(a, ctx=None):
    """One run. ctx (a dict, optional) receives the run's context and its current step, so that main() can still
    write notifications.json and the run summary when a step raises."""
    ctx = {} if ctx is None else ctx
    now = (dt.datetime.fromisoformat(a.now) if a.now else dt.datetime.now(TZ))
    now = now.replace(tzinfo=TZ) if now.tzinfo is None else now.astimezone(TZ)
    now_local = now.replace(tzinfo=None).isoformat(timespec="seconds")
    now_ts = int(now.timestamp())
    state, out = os.path.abspath(a.state_dir), os.path.abspath(a.out_dir)
    work = os.path.join(out, "work")
    site = os.path.join(out, "site", "patco")
    published = os.path.join(site, "realtime.pb")
    prev_feed = a.prev_feed or published
    os.makedirs(state, exist_ok=True)
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work)
    os.makedirs(site, exist_ok=True)
    disc_dir = os.path.join(state, "discovery")
    summary = {"version": VERSION, "now": now.isoformat(), "mode": "live" if a.live else "offline",
               "inputs": {"page": os.path.abspath(a.page) if a.page else a.page_url, "gtfs": os.path.abspath(a.gtfs),
                          "prod_csv_folder": a.prod_csv_folder, "feed_data_folder": a.feed_data_folder or
                          a.prod_csv_folder, "files_map": a.files_map, "files_dir": a.files_dir,
                          "files_cache": a.files_cache, "state_dir": state, "out_dir": out,
                          "tu_horizon_days": a.tu_horizon_days, "horizon_days": a.horizon_days,
                          "suppress_file": os.path.abspath(a.suppress_file) if a.suppress_file else None},
               "steps": {}}
    notes, info = [], []
    ran = set()   # stages that completed (write_notifications resolves only their keys)
    ctx.update(now=now, state=state, out=out, summary=summary, notes=notes, info=info, ran=ran, step="discovery")

    def finish(code, why):
        if code in (0, 3):
            ran.add("publish")
        summary["exit_code"] = code
        summary["result"] = why
        nd = write_notifications(out, state, now, notes, info, ran)
        summary["notifications"] = {"issues": len(nd["issues"]),
                                    "issue_keys": [n["key"] for n in nd["issues"]],
                                    "resolved": [n["key"] for n in nd["resolved"]],
                                    "carried": nd["carried"], "stages_ran": nd["stages_ran"]}
        with open(os.path.join(out, "run_summary.json"), "w") as f:
            json.dump(summary, f, indent=1, sort_keys=True, default=str)
        with open(os.path.join(out, "run_summary.md"), "w") as f:
            f.write(summary_md(summary))
        print(json.dumps({"exit_code": code, "result": why, "published": summary.get("published")}, sort_keys=True))
        return code

    # ---------------------------------------------------------------- 1. discovery
    _test_crash(a, "discovery")
    sys.path.insert(0, HERE)
    import patco_discover_fetch as F
    # The owner's suppress list (optional). A file that is missing or invalid (unreadable, not a JSON list of strings,
    # an entry with a lone surrogate) does not stop the run, because that would freeze the whole feed: it opens an
    # issue (suppress_file_missing / suppress_file_invalid) and this run uses the last valid list
    # (state-dir/suppress_last_valid.json, written whenever the file loads). So a wrong path or a checkout problem does
    # not publish again a special the owner withdrew. Nothing is suppressed only when no list was ever saved; a saved
    # list that is no longer valid is ignored.
    sup_last = os.path.join(state, "suppress_last_valid.json")

    def _last_valid():
        try:
            with open(sup_last) as fh:
                d_ = json.load(fh)
            return F.valid_suppress_list(d_.get("urls"), sup_last), d_.get("saved_at")
        except (OSError, ValueError, AttributeError, RecursionError):
            return [], None

    def _last_txt(last, saved):
        return ("%d URL(s), saved %s: %s" % (len(last), saved, ", ".join(last)[:600]) if saved else
                "none saved yet: nothing suppressed")
    sup_missing = bool(a.suppress_file) and not os.path.exists(a.suppress_file)
    if sup_missing:
        last, saved = _last_valid()
        a.suppress_urls = last
        summary["inputs"]["suppress_file_fallback"] = {"urls": last, "saved_at": saved}
        notes.append({"key": "patco-hourly:suppress_file_missing", "severity": "issue", "source": "hourly",
                      "stage": "discovery", "kinds": ["suppress_file_missing"],
                      "title": "PATCO suppress file missing (last valid list used)",
                      "body": "--suppress-file %s does not exist. The feed is still published; this run uses the last "
                              "valid suppress list (%s). If the path is right, commit the file again; to suppress "
                              "nothing, commit an empty list []." % (a.suppress_file, _last_txt(last, saved))})
    else:
        try:
            a.suppress_urls = F.load_suppress_file(a.suppress_file)
            if a.suppress_file:
                try:   # a failed save never discards the list just loaded
                    with open(sup_last, "w") as fh:
                        json.dump({"suppress_file": os.path.abspath(a.suppress_file), "urls": list(a.suppress_urls),
                                   "saved_at": now.isoformat()}, fh, indent=1, sort_keys=True)
                except OSError:
                    pass
        except (OSError, ValueError, RecursionError) as ex:
            last, saved = _last_valid()
            a.suppress_urls = last
            summary["inputs"]["suppress_file_fallback"] = {"urls": last, "saved_at": saved}
            notes.append({"key": "patco-hourly:suppress_file_invalid", "severity": "issue", "source": "hourly",
                          "stage": "discovery", "kinds": ["suppress_file_invalid"],
                          "title": "PATCO suppress file unreadable (last valid list used)",
                          "body": "--suppress-file %s: %s: %s. The feed is still published; this run uses the last "
                                  "valid suppress list (%s). Fix the file: it must be a JSON list of URL strings, e.g. "
                                  "[\"https://www.ridepatco.org/schedules/TW_2026-12-27.pdf\"] (an empty list is [])."
                                  % (a.suppress_file, type(ex).__name__, ascii(str(ex))[1:-1][:300],
                                     _last_txt(last, saved))})
    summary["inputs"]["suppress_urls"] = list(a.suppress_urls)
    if a.live:
        res, dinfo = discovery_live(a, disc_dir)
    else:
        fetched_at = dt.datetime.fromisoformat(a.fetched_at) if a.fetched_at else now
        fetched_at = fetched_at.replace(tzinfo=TZ) if fetched_at.tzinfo is None else fetched_at
        res, dinfo = discovery_offline(a, disc_dir, fetched_at)
    notes += discovery_notes(res)
    info += [{"source": "discovery", "code": n["code"], "key": n["key"], "message": n["message"]}
             for n in res.get("notifications") or [] if n.get("severity") != "issue"]
    summary["steps"]["discovery"] = dict(dinfo, page_status=res["page_status"], authoritative=res["authoritative"],
                                         fetched_at=res["fetched_at"], items=[
            {k: it.get(k) for k in ("url", "service_date", "status", "status_group", "kind", "link_text")}
            | ({"carried": it["carried"]} if it.get("carried") else {})
            for it in res.get("items") or []],
        publish=[{k: p.get(k) for k in ("service_date", "url", "mode", "status", "alert_only_reason", "group_status",
                                       "directions", "change")} | {"date_status": p["date"]["status"]}
                 | ({"carried": p["carried"]} if p.get("carried") else {})
                 for p in res.get("publish") or []],
        issue_keys=res.get("issue_keys"))
    if not res["authoritative"]:
        return finish(2, "discovery page not authoritative (%s): nothing published, previous file kept" %
                      res["page_status"])
    ran.add("discovery")

    # ---------------------------------------------------------------- 2. parse (child process, cached by sha256)
    ctx["step"] = "parse"
    _test_crash(a, "parse")
    today = dt.datetime.fromisoformat(res["fetched_at"]).astimezone(TZ).date().isoformat()
    code_hash = parser_code_hash()
    pmap, prs = {}, []
    injected = json.load(open(a.test_parses)) if a.test_parses else {}   # test hook: parse JSONs by URL
    for p in res.get("publish") or []:
        if not p.get("trip_updates_allowed") or p.get("kind") != "pdf":
            continue
        if p["url"] in injected:
            r = dict(url=p["url"], sha256=p.get("sha256"), file=safe_basename(p["url"]), status="test_injected",
                     parsed=os.path.abspath(injected[p["url"]]), **_parse_brief(injected[p["url"]]))
        else:
            try:
                r = parse_pdf(p, state, today, code_hash)
            except Exception as ex:  # noqa: BLE001  (one PDF's parse failure costs only that date's trip updates)
                r = dict(url=p["url"], sha256=p.get("sha256"), file=safe_basename(p["url"]), status="failed",
                         parsed=None, error="%s: %s" % (type(ex).__name__, str(ex)[:200]))
        prs.append(r)
        pmap[p["url"]] = r.get("parsed")
        if r["status"] in ("failed", "no_local_file"):
            notes.append({"key": "patco-hourly:parse_failed:%s" % p["url"], "severity": "issue", "source": "hourly",
                          "kinds": ["parse_failed"], "title": "PATCO parse failed: %s" % r["file"],
                          "body": "%s (%s): %s; the date gets an alert only" % (p["url"], p.get("sha256"),
                                                                               r.get("error") or r["status"])})
    summary["steps"]["parse"] = {"parser_code_sha256": code_hash, "parser_today": today, "files": prs}
    ran.add("parse")
    pm = os.path.join(work, "parsed_map.json")
    with open(pm, "w") as f:
        json.dump(pmap, f, indent=1, sort_keys=True)

    # ---------------------------------------------------------------- 3. build
    ctx["step"] = "build"
    _test_crash(a, "build")
    bdir = os.path.join(work, "build")

    def build(extra, odir, parsed_map, feed_data_folder=None):
        cmd = [sys.executable, "-I", os.path.join(HERE, "patco_build_feed.py"),
               "--discovery-result", os.path.join(disc_dir, "discover_result.json"), "--parsed-map", parsed_map,
               "--gtfs", os.path.abspath(a.gtfs), "--static-version", a.prod_csv_folder,
               "--feed-data-folder", feed_data_folder or a.feed_data_folder or a.prod_csv_folder, "--policy", "owner",
               "--reflected-text", "--plain-alerts", "--now", now_local, "--horizon-days", str(a.horizon_days),
               "--tu-horizon-days", str(a.tu_horizon_days), "--out-dir", odir,
               "--state", os.path.join(odir, "builder_state.json")] + extra
        for d in a.test_fail_trip_updates:
            cmd += ["--test-fail-trip-updates", d]
        os.makedirs(odir, exist_ok=True)
        p = subprocess.run(cmd, capture_output=True, text=True)
        with open(os.path.join(odir, "build.log"), "w") as f:
            f.write(p.stdout + p.stderr)
        return p.returncode, (p.stderr.strip().splitlines() or [""])[-1][:300]

    rc, err = build([], bdir, pm)
    degraded = False
    if rc == 2:   # never silent: an issue says why nothing was published
        notes.append({"key": "patco-hourly:builder_refused", "severity": "issue", "source": "hourly", "stage": "build",
                      "kinds": ["builder_refused"], "title": "PATCO builder refused to build (nothing published)",
                      "body": "patco_build_feed.py exit 2: %s; the previously published realtime.pb stays live "
                              "unchanged until this is fixed" % (err or "(no message)")})
        return finish(2, "builder refused the discovery result (%s): nothing published" % (err or "no message"))
    withheld = []
    if rc == 0:
        # Validate the trip updates now. When the validator's errors all belong to some service dates, rebuild with
        # those dates' trip updates withheld (their alerts say 'not reflected'), so the other dates keep theirs.
        # Errors that cannot be tied to a date are handled in step 4: all trip updates are withheld.
        v0 = run_validator(None, os.path.join(bdir, "patco_trip_updates.pb"), a.gtfs, now_local,
                           os.path.join(bdir, "printed_as_given.json"), os.path.join(work, "validate_pre_trip_updates.log"))
        rej = rejected_dates(v0)
        summary["steps"]["validate_pre"] = dict(v0, rejected_dates=rej)
        if rej:
            bw = os.path.join(work, "build_withheld")
            extra = []
            for d in rej:
                extra += ["--withhold-trip-updates", d]
            rcw, errw = build(extra, bw, pm)
            if rcw == 0:
                bdir, withheld = bw, rej
                notes.append({"key": "patco-hourly:trip_updates_rejected", "severity": "issue", "source": "hourly",
                              "stage": "publish", "kinds": ["trip_updates_rejected"],
                              "title": "PATCO trip updates rejected by the validator for %s" % ", ".join(rej),
                              "body": "the validator rejected the trip updates of %s (%s errors): %s. Those dates are "
                                      "published as alerts only ('not reflected in RailMe'); the other dates keep their "
                                      "trip updates." % (", ".join(rej), v0["errors"], "; ".join(v0["error_lines"][:10]))})
    if rc != 0:
        # the full build crashed: alerts only from discovery's list (no parses), worded "not reflected"
        notes.append({"key": "patco-hourly:builder_failed", "severity": "issue", "source": "hourly",
                      "kinds": ["builder_failed"], "title": "PATCO builder failed",
                      "body": "patco_build_feed.py exit %d: %s; published whole-day alerts only" % (rc, err)})
        empty = os.path.join(work, "parsed_map_empty.json")
        with open(empty, "w") as f:
            f.write("{}")
        bdir = os.path.join(work, "build_degraded")
        rc2, err2 = build(["--alerts-only"], bdir, empty)
        if rc2 != 0:
            return finish(2, "builder failed (%s) and the alerts-only rebuild failed too (%s): nothing published" %
                          (err, err2))
        degraded = True
    else:
        ran.add("build")
    dec = json.load(open(os.path.join(bdir, "decisions.json")))
    fnd = json.load(open(os.path.join(bdir, "findings.json")))
    for n in fnd.get("notifications") or []:
        notes.append({"key": n["key"], "severity": "issue", "source": "builder", "kinds": n["kinds"],
                      "title": n["title"], "body": n["body"]})
    info += [{"source": "builder", "code": f["kind"], "key": f["key"], "message": f["summary"][:300]}
             for f in fnd.get("findings") or [] if not f.get("notify")]
    summary["steps"]["build"] = {"dir": bdir, "degraded": degraded, "decisions": [
        {k: d.get(k) for k in ("service_date", "url", "mode", "published", "alert_wording", "trip_updates_included",
                               "tu_failed", "whole_day", "window_source", "windows", "human_check")}
        | {"file": d["file"]["base"], "date_rule": (d.get("date_rule") or {}).get("status"),
           "alert": (d.get("alert") or {}).get("description")}
        for d in dec["decisions"]], "trip_update_failures": dec.get("trip_update_failures") or []}
    tu_fail = list(dec.get("trip_update_failures") or [])

    alerts_pb = os.path.join(bdir, "patco_alerts.pb")
    plain_pb = os.path.join(bdir, "patco_alerts_plain.pb")
    tu_pb = os.path.join(bdir, "patco_trip_updates.pb")
    pag = os.path.join(bdir, "printed_as_given.json")
    if a.test_break_trip_updates:   # test hook: an unreadable trip-updates part
        with open(tu_pb, "wb") as f:
            f.write(b"\xff\xff\xff not a protobuf")

    # ---------------------------------------------------------------- 4. validate the parts
    ctx["step"] = "publish"
    _test_crash(a, "publish")
    vdir = os.path.join(work, "validate")
    os.makedirs(vdir)
    v_alerts = run_validator(alerts_pb, None, a.gtfs, now_local, None, os.path.join(vdir, "parts_alerts.log"))
    force = None
    try:
        v_tu = run_validator(None, tu_pb, a.gtfs, now_local, pag, os.path.join(vdir, "parts_trip_updates.log"))
        if v_tu["errors"] is None:
            force = "the validator could not read the trip-updates part (exit %s)" % v_tu["rc"]
        elif v_tu["errors"] != 0:
            force = "the validator rejected the trip updates (%s errors: %s)" % (v_tu["errors"],
                                                                                 "; ".join(v_tu["first_errors"][:3]))
        else:
            wp, _ = wording_check(load_feed(alerts_pb), load_feed(tu_pb))
            if wp:
                force = "per-alert wording rule broken: %s" % "; ".join(wp[:3])
    except Exception as ex:  # noqa: BLE001  (unreadable trip-updates part)
        v_tu = {"errors": None, "exception": "%s: %s" % (type(ex).__name__, ex)}
        force = "trip-updates part unreadable (%s)" % v_tu["exception"]
    summary["steps"]["validate_parts"] = {"alerts": v_alerts, "trip_updates": v_tu}
    if v_alerts["errors"] != 0:
        v_plain = run_validator(plain_pb, None, a.gtfs, now_local, None, os.path.join(vdir, "parts_plain.log"))
        summary["steps"]["validate_parts"]["alerts_plain"] = v_plain
        if v_plain["errors"] != 0:
            notes.append({"key": "patco-hourly:validation_failed", "severity": "issue", "source": "hourly",
                          "kinds": ["validation_failed"], "title": "PATCO feed failed validation",
                          "body": "alerts: %s" % "; ".join(v_alerts["first_errors"][:5])})
            return finish(2, "the alerts fail validation: nothing published, previous file kept")
        force = force or "the alerts with the 'reflected' wording fail validation"

    # ---------------------------------------------------------------- 5. combine (+ 6. validate the one file)
    rstate = os.path.join(state, "realtime_state.json")
    new_state = os.path.join(work, "realtime_state.new.json")
    cand = os.path.join(work, "realtime.pb")
    prev_ts = None
    if os.path.exists(prev_feed):
        try:
            prev_ts = load_feed(prev_feed).header.timestamp
        except Exception:  # noqa: BLE001
            prev_ts = None
    if os.path.exists(rstate):
        prev_ts = max(prev_ts or 0, json.load(open(rstate)).get("timestamp") or 0) or None

    def combine(force_reason):
        cmd = [sys.executable, "-I", os.path.join(HERE, "patco_combine_feeds.py"), "--alerts", alerts_pb,
               "--trip-updates", tu_pb, "--fallback-alerts", plain_pb, "--alerts-only-on-tu-error",
               "--state", rstate, "--state-out", new_state, "--prev-feed", prev_feed, "--now-ts", str(now_ts),
               "--out", cand, "--report", os.path.join(work, "combine_report.json")]
        if force_reason:
            cmd += ["--force-alerts-only", force_reason]
        p = subprocess.run(cmd, capture_output=True, text=True)
        with open(os.path.join(work, "combine.log"), "a") as f:
            f.write(p.stdout + p.stderr)
        rep = json.load(open(os.path.join(work, "combine_report.json"))) if p.returncode in (0, 3) else None
        return p.returncode, rep

    def validate_combined(tag):
        pa, pt = os.path.join(vdir, "%s_alerts_part.pb" % tag), os.path.join(vdir, "%s_trip_updates_part.pb" % tag)
        n_a, n_t = split_feed(cand, pa, pt)
        v = run_validator(pa, pt, a.gtfs, now_local, pag, os.path.join(vdir, "%s_realtime.log" % tag))
        probs, per, m = combined_checks(cand, prev_ts, a.prod_csv_folder)
        return {"validator": v, "checks": probs, "wording": per, "alerts": n_a, "trip_updates": n_t}, m

    def combine_failed(code):   # never silent: an issue says why nothing was published
        log = open(os.path.join(work, "combine.log")).read() if os.path.exists(os.path.join(work, "combine.log")) else ""
        notes.append({"key": "patco-hourly:combine_failed", "severity": "issue", "source": "hourly", "stage": "publish",
                      "kinds": ["combine_failed"], "title": "PATCO combine step failed (nothing published)",
                      "body": "patco_combine_feeds.py exit %d: %s; the previously published realtime.pb stays live "
                              "unchanged until this is fixed" % (code, (log.strip().splitlines() or [""])[-1][:300])})
        return finish(2, "combine failed (exit %d): nothing published" % code)

    crc, rep = combine(force)
    if crc not in (0, 3):
        return combine_failed(crc)
    vres, m = validate_combined("final")
    if (vres["validator"]["errors"] != 0 or vres["checks"]) and crc == 0:
        force = "the combined file failed validation (%s; %s)" % (vres["validator"]["first_errors"][:2],
                                                                   vres["checks"][:2])
        summary["steps"]["validate_combined_first"] = vres
        crc, rep = combine(force)
        if crc not in (0, 3):
            return combine_failed(crc)
        vres, m = validate_combined("final_alerts_only")
    summary["steps"]["combine"] = rep
    summary["steps"]["validate_combined"] = vres
    if vres["validator"]["errors"] != 0 or vres["checks"]:
        notes.append({"key": "patco-hourly:validation_failed", "severity": "issue", "source": "hourly",
                      "kinds": ["validation_failed"], "title": "PATCO feed failed validation",
                      "body": "realtime.pb: %s %s" % (vres["validator"]["first_errors"][:5], vres["checks"][:5])})
        return finish(2, "realtime.pb fails validation: nothing published, previous file kept")

    # ---------------------------------------------------------------- 7. publish
    extra_files = site_extra_files(os.path.join(out, "site"))
    if extra_files:   # the published site holds exactly patco/realtime.pb, nothing else
        notes.append({"key": "patco-hourly:site_unexpected_files", "severity": "issue", "source": "hourly",
                      "stage": "publish", "kinds": ["site_unexpected_files"],
                      "title": "PATCO site directory holds unexpected files (nothing published)",
                      "body": "files under out/site other than patco/realtime.pb: %s. Nothing was published; check "
                              "the runner (a parser exploit could write there)." % extra_files[:20]})
        return finish(2, "unexpected files in the site directory: nothing published")
    data = open(cand, "rb").read()
    old = open(published, "rb").read() if os.path.exists(published) else None
    if old != data:
        shutil.copyfile(cand, published + ".tmp")
        os.replace(published + ".tmp", published)
    shutil.copyfile(new_state, rstate + ".tmp")
    os.replace(rstate + ".tmp", rstate)
    summary["published"] = {"path": published, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
                            "file_rewritten": old != data, "content_changed": rep.get("content_changed"),
                            "header_timestamp": m.header.timestamp,
                            "header_time": dt.datetime.fromtimestamp(m.header.timestamp, TZ).isoformat(),
                            "mode": rep["mode"], "entities": len(m.entity),
                            "alert_entities": vres["alerts"], "trip_update_entities": vres["trip_updates"],
                            "trip_updates_by_date": tu_counts(m), "alerts": decode_alerts(m)}
    # exit 3 also when trip updates were withheld because of an error rather than by the rule: a builder exception on
    # one PDF, dates the validator rejected, or a feedData folder that is not the one used
    unit_failed = sorted("%s %s" % (d.get("service_date"), os.path.basename(d.get("url") or ""))
                         for d in dec.get("decisions") or [] if d.get("unit_failed"))
    # The folder mismatch counts only when at least one decision would have had trip updates without the builder's
    # feedData gate; otherwise there is nothing to withhold (an info entry, exit 0). The answer comes from the
    # builder's own rules: a probe build with the gate open (--feed-data-folder = --prod-csv-folder, same inputs,
    # written to work/build_folder_probe, never published); a decision that would have had trip updates =
    # trip_updates_included > 0 there (so 0 for a date whose trains have all run, an alert-only date, a skip). If the
    # probe cannot be built, the mismatch counts (exit 3).
    folder_differs = bool(a.feed_data_folder and a.feed_data_folder != a.prod_csv_folder)
    folder_blocked = []
    if folder_differs and not degraded:
        pdir = os.path.join(work, "build_folder_probe")
        rcp, errp = build([], pdir, pm, feed_data_folder=a.prod_csv_folder)
        pdec = os.path.join(pdir, "decisions.json")
        if rcp == 0 and os.path.exists(pdec):
            folder_blocked = sorted("%s %s" % (d.get("service_date"), os.path.basename(d.get("url") or ""))
                                    for d in json.load(open(pdec)).get("decisions") or []
                                    if int(d.get("trip_updates_included") or 0) > 0)
        else:
            folder_blocked = ["(probe build with the folder gate open failed: %s)" % (errp or "exit %d" % rcp)]
        summary["steps"]["build"]["folder_probe"] = {"dir": pdir, "rc": rcp, "would_have_trip_updates": folder_blocked}
    folder_mismatch = folder_differs and bool(folder_blocked)
    if folder_differs and not folder_blocked:
        info.append({"source": "hourly", "code": "feed_data_folder_differs", "key": "feed_data_folder_differs",
                     "message": "feedData names RailMe folder %s but this run used %s; no decision would have had trip "
                                "updates, so nothing was withheld" % (a.feed_data_folder, a.prod_csv_folder)})
    fallback = crc == 3 or bool(tu_fail) or degraded or bool(withheld) or bool(unit_failed) or folder_mismatch
    if withheld:
        summary["published"]["trip_updates_withheld_for"] = withheld
    if fallback:
        why = force or ("trip updates failed for %s" % ", ".join("%s %s" % (x["service_date"], x["file"])
                                                                for x in tu_fail) if tu_fail else
                        "builder degraded to alerts only" if degraded else
                        "the validator rejected the trip updates of %s" % withheld if withheld else
                        "the builder failed on %s" % ", ".join(unit_failed) if unit_failed else
                        "feedData names RailMe folder %s but trip updates would come from %s (%s)" % (
                            a.feed_data_folder, a.prod_csv_folder, ", ".join(folder_blocked)) if folder_mismatch else
                        "trip-updates part unusable: %s" % "; ".join(rep.get("problems") or []))
        notes.append({"key": "patco-hourly:trip_updates_fallback", "severity": "issue", "source": "hourly",
                      "kinds": ["trip_updates_fallback"], "title": "PATCO feed published without (some) trip updates",
                      "body": "%s. The alerts concerned say 'not reflected in RailMe'." % why})
        return finish(3, "published with fallback: %s" % why)
    return finish(0, "published")


def summary_md(s):
    L = ["# PATCO hourly run %s" % s["now"], "",
         "- exit code **%s**: %s" % (s.get("exit_code"), s.get("result")),
         "- mode: %s; page: %s" % (s["mode"], s["inputs"]["page"])]
    if s.get("crash"):
        L.append("- CRASHED in the %s step: %s" % (s["crash"]["step"], s["crash"]["exception"][:300]))
    d = s["steps"].get("discovery") or {}
    L.append("- discovery: page_status %s, authoritative %s, %d items, %d files to publish" % (
        d.get("page_status"), d.get("authoritative"), len(d.get("items") or []), len(d.get("publish") or [])))
    for p in d.get("publish") or []:
        L.append("  - %s %s: %s (%s%s; date %s)%s" % (p["service_date"], p["url"], p["mode"], p["status"],
                                                     ", " + p["alert_only_reason"] if p.get("alert_only_reason") else "",
                                                     p["date_status"], " CARRIED (%s, missing %d run(s))" % (
                                                         p["carried"]["reason"], p["carried"]["missing_runs"])
                                                     if p.get("carried") else ""))
    for r in (s["steps"].get("parse") or {}).get("files") or []:
        L.append("- parse %s: %s (confidence %s, agree %s)" % (r["file"], r["status"], r.get("confidence"),
                                                               r.get("agree")))
    for x in (s["steps"].get("build") or {}).get("decisions") or []:
        L.append("- decision %s %s: %s -> %s [alert wording %s]" % (x["service_date"], x["file"], x["mode"],
                                                                    x.get("published"), x.get("alert_wording")))
    p = s.get("published")
    if p:
        L += ["", "## realtime.pb", "", "- %d bytes, %d entities (%d alerts, %d trip updates), header.timestamp %s "
              "(%s), content changed: %s, mode %s" % (p["bytes"], p["entities"], p["alert_entities"],
                                                      p["trip_update_entities"], p["header_timestamp"],
                                                      p["header_time"], p["content_changed"], p["mode"]),
              "- trip updates by date: %s" % p["trip_updates_by_date"], ""]
        for al in p["alerts"]:
            L.append("- `%s` %s | %s | %s" % (al["entity_id"], al["header"].replace("\n", " / "), al["description"],
                                              al["url"]))
    n = s.get("notifications") or {}
    L += ["", "## Notifications: %d issue(s)" % n.get("issues", 0), ""] + ["- `%s`" % k for k in n.get("issue_keys")
                                                                          or []]
    return "\n".join(L) + "\n"


def _nonneg_int(v):
    """argparse type: an integer >= 0 (so --horizon-days -1 is refused)."""
    try:
        n = int(v)
    except ValueError:
        raise argparse.ArgumentTypeError("not an integer: %r" % v)
    if n < 0:
        raise argparse.ArgumentTypeError("must be >= 0: %r" % v)
    return n


def main():
    if len(sys.argv) >= 2 and sys.argv[1] == "--parse-child":
        ap = argparse.ArgumentParser()
        ap.add_argument("--parse-child", nargs=2, metavar=("PDF", "OUT_JSON"))
        ap.add_argument("--today", required=True)
        c = ap.parse_args()
        parse_child(c.parse_child[0], c.parse_child[1], c.today)
        return 0
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--state-dir", required=True)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--gtfs", required=True, help="RailMe static GTFS folder")
    ap.add_argument("--prod-csv-folder", required=True, help="its prodCsvFolder name (feed_version, trip_id source)")
    ap.add_argument("--feed-data-folder", help="prodCsvFolder named in feedData.json now (default: --prod-csv-folder)")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--live", action="store_true")
    g.add_argument("--offline", action="store_true")
    ap.add_argument("--page", help="offline: saved schedules.asp")
    ap.add_argument("--page-url", default=PAGE_URL)
    ap.add_argument("--files-map")
    ap.add_argument("--files-dir")
    ap.add_argument("--files-cache")
    ap.add_argument("--fetched-at", help="offline: fetch time of the saved page (default --now)")
    ap.add_argument("--now", help="America/New_York time of the run, e.g. 2026-12-26T18:19:41 (default: now)")
    ap.add_argument("--horizon-days", type=_nonneg_int, default=7)   # >= 0
    ap.add_argument("--tu-horizon-days", type=int, default=7)
    ap.add_argument("--prev-feed")
    ap.add_argument("--suppress-file", help="owner suppress list, a JSON list of URLs (optional)")
    ap.add_argument("--test-fail-trip-updates", action="append", default=[], help=argparse.SUPPRESS)
    ap.add_argument("--test-break-trip-updates", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--test-parses", help=argparse.SUPPRESS)   # JSON {url: parse JSON}: replaces the parse step
    ap.add_argument("--test-crash-in", choices=STAGES, help=argparse.SUPPRESS)   # test hook: raise in that step
    a = ap.parse_args()
    if a.offline and not a.page:
        ap.error("--offline needs --page")
    if a.live and (a.page or a.files_map or a.files_dir or a.files_cache or a.fetched_at or a.now):
        ap.error("--live takes no --page/--files-*/--fetched-at/--now")
    ctx = {}
    try:
        return run(a, ctx)
    except Exception as ex:  # noqa: BLE001  (never a silent exit 1 without notifications.json)
        return crashed(ctx, ex)


def crashed(ctx, ex):
    """A step raised. Write notifications.json with the issue patco-hourly:<step>_crashed (the other issues of this
    run so far are kept; issues of steps that did not complete are carried, not resolved) and the run summary, and
    exit 2: nothing is published, the previous realtime.pb stays live, and the workflow's notify job still runs.
    Without the run's context (the crash came before it existed) the exception is re-raised (exit 1)."""
    import traceback
    if not ctx.get("out"):
        raise ex
    step = ctx.get("step") or "discovery"
    tb = traceback.format_exception(type(ex), ex, ex.__traceback__)
    tail = "".join(tb[-6:]).strip()
    notes = list(ctx["notes"]) + [{
        "key": "patco-hourly:%s_crashed" % step, "severity": "issue", "source": "hourly", "stage": step,
        "kinds": ["%s_crashed" % step], "title": "PATCO hourly job crashed in the %s step (nothing published)" % step,
        "body": "%s: %s\n\nThe previously published realtime.pb stays live unchanged until a run gets through. "
                "Traceback (last lines):\n%s" % (type(ex).__name__, str(ex)[:500], tail[-3000:])}]
    summary = ctx["summary"]
    nd = write_notifications(ctx["out"], ctx["state"], ctx["now"], notes, ctx["info"], ctx["ran"])
    why = "crashed in the %s step (%s: %s): nothing published, previous file kept" % (step, type(ex).__name__,
                                                                                      str(ex)[:200])
    summary.update(exit_code=2, result=why, crash={"step": step, "exception": "%s: %s" % (type(ex).__name__, ex),
                                                   "traceback_tail": tail[-3000:]})
    summary.pop("published", None)
    summary["notifications"] = {"issues": len(nd["issues"]), "issue_keys": [n["key"] for n in nd["issues"]],
                                "resolved": [n["key"] for n in nd["resolved"]], "carried": nd["carried"],
                                "stages_ran": nd["stages_ran"]}
    with open(os.path.join(ctx["out"], "run_summary.json"), "w") as f:
        json.dump(summary, f, indent=1, sort_keys=True, default=str)
    with open(os.path.join(ctx["out"], "run_summary.md"), "w") as f:
        f.write(summary_md(summary))
    print(json.dumps({"exit_code": 2, "result": why, "published": None}, sort_keys=True))
    return 2


if __name__ == "__main__":
    sys.exit(main())
