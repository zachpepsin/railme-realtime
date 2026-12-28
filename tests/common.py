"""Paths and small helpers shared by the tests in this folder.

Importing this module puts ../patco/ first on sys.path, so a test can then `import patco_build_feed` etc. and gets
the pipeline code of this repo. Each test file starts with

    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import common

because `python -I` (how every test is run) does not put the script's own folder on sys.path.

Inputs come only from tests/fixtures/ (see fixtures/README.md). Tests that write files write under tests/_out/<name>/
(cleared at the start of each run, kept afterwards so a failing run can be inspected) or under a temporary folder.
"""
import hashlib
import json
import os
import shutil
import sys

TESTS = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(TESTS)
PATCO = os.path.join(REPO, "patco")
FIXTURES = os.path.join(TESTS, "fixtures")
WEB = os.path.join(FIXTURES, "web")                        # copies of PATCO web pages and PDFs
OUT_ROOT = os.path.join(TESTS, "_out")

GTFS_FOLDER = "patco_20251201_faresV2"                     # RailMe's static GTFS for PATCO (prodCsvFolder name)
GTFS = os.path.join(FIXTURES, GTFS_FOLDER)
LIVE_PAGE = os.path.join(WEB, "schedules.asp.html")       # schedules.asp as saved 2026-12-24 19:51 New York
LIVE_RUN_INDEX = os.path.join(FIXTURES, "live_run_2026-12-26_file_index.json")
EXPECTED_PARSES = os.path.join(FIXTURES, "expected_parses")
OLD_CODE = os.path.join(FIXTURES, "old_code")
WAYBACK_PAGES = os.path.join(WEB, "schedules_asp_wayback.tar.gz")

HOURLY = os.path.join(PATCO, "patco_hourly.py")
BUILD_FEED = os.path.join(PATCO, "patco_build_feed.py")
COMBINE_FEEDS = os.path.join(PATCO, "patco_combine_feeds.py")

if PATCO not in sys.path:
    sys.path.insert(0, PATCO)


def web(name):
    """Path of a saved PATCO file in fixtures/web/."""
    return os.path.join(WEB, name)


def out_dir(name):
    """tests/_out/<name>/, emptied first."""
    d = os.path.join(OUT_ROOT, name)
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    return d


def make_live_fetch_cache(dst):
    """Rebuild in dst the fetch-layer cache of the live run of 2026-12-26 18:19 (New York): file_index.json plus
    files/<sha256>/body.bin, the layout patco_hourly.py --files-cache reads. The index is the run's own; the bodies
    are the five ridepatco.org PDFs in fixtures/web/ (each one checked against the sha256 in the index)."""
    with open(LIVE_RUN_INDEX) as fh:
        idx = json.load(fh)
    os.makedirs(os.path.join(dst, "files"), exist_ok=True)
    for url, rec in sorted(idx.items()):
        src = web(url.rsplit("/", 1)[1])
        with open(src, "rb") as fh:
            body = fh.read()
        if hashlib.sha256(body).hexdigest() != rec["sha256"]:
            raise SystemExit("fixture %s does not match %s (sha256)" % (src, LIVE_RUN_INDEX))
        d = os.path.join(dst, "files", rec["sha256"])
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "body.bin"), "wb") as fh:
            fh.write(body)
    shutil.copyfile(LIVE_RUN_INDEX, os.path.join(dst, "file_index.json"))
    return dst
