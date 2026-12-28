"""Unit tests for patco_discover.discover(), patco_dates and the fetch-layer guards (offline; no external
network: the only sockets are to a test HTTP server on 127.0.0.1, and DNS is stubbed where a host name is checked).

run:  python -I tests/test_discovery.py [-v]

The one fixture read is fixtures/web/schedules_asp_wayback.tar.gz (141 archived copies of the schedules page, 2015 to
2026), for the check that every link ever listed there resolves to the same URL as with plain urljoin, apart from the
known names with spaces; that check is skipped when the file is missing.
"""
import datetime as dt
import functools
import http.client
import http.server
import io
import itertools
import json
import os
import shutil
import socket
import sys
import tarfile
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock
from urllib.parse import urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common                       # noqa: E402  (puts patco/ on sys.path)
import patco_discover as P          # noqa: E402
import patco_discover_fetch as F    # noqa: E402
import patco_dates as PD            # noqa: E402

PAGE_URL = "https://www.ridepatco.org/schedules/schedules.asp"
TT_OLD = "../pdf/PATCO_Timetable_2025-12-01.pdf"
TT_OLD_ABS = "https://www.ridepatco.org/pdf/PATCO_Timetable_2025-12-01.pdf"
S = "https://www.ridepatco.org/schedules/"

# modelled on the live markup (archived copy 20261206091627.html in fixtures/web/schedules_asp_wayback.tar.gz), incl. its
# mis-nested </H2></B>, unclosed <LI> and the trailing <hr>
TEMPLATE = """<html><head><title>PATCO | Train Schedules</title></head><body>
<table border='0' width='90%'>
<tr><td> <H2><B>Timetable</H2></B>
<table><tr><td><P><B>Effective {eff}</B></BR>
<img src="x.gif"> <a href="{tt}" target="_blank">PATCO Timetable</a><BR>
<P>Please check below for any special schedules in effect.</td></tr></table>
</td></tr>
<tr><td>
<H2><B>{heading}</H2></B>
<UL>
{items}
</UL>
</td></tr>
<tr><td><hr noshade size='1'></td></tr>
<tr><td><P><B>Need assistance?</B> 24/7 Customer Service is available.</p></td></tr>
</table></body></html>"""


def page(items, heading="Special Schedule(s)", tt=TT_OLD, eff="12/1/2025"):
    return TEMPLATE.format(items="\n".join(items), heading=heading, tt=tt, eff=eff).encode()


def li(href, text, extra=""):
    return '<LI><A HREF="%s">%s</A>%s' % (href, text, extra)


def pdf(sha, title, dirs=("eastbound", "westbound"), pts=None):
    return {"status": 200, "kind": "pdf", "sha256": sha, "bytes": 100000, "title": title,
            "title_text": (title or "") + "\nTo Lindenwold\nTo Philadelphia", "page_text_sha": pts or [sha + "-p1"],
            "directions": list(dirs)}


def at(s):
    return dt.datetime.fromisoformat(s).astimezone(dt.timezone.utc)


NOW = at("2026-12-26T10:00:00-05:00")
CFG = {"known_hosts": F.DEFAULT_KNOWN}


def run(items, files=None, prev=None, now=NOW, cfg=None, **kw):
    return P.discover(page(items, **kw), PAGE_URL, now, files or {}, prev, dict(CFG, **(cfg or {})))


def issues(r, code=None):
    return [n for n in r["notifications"] if n["severity"] == "issue" and (code is None or n["code"] == code)]


def infos(r, code):
    return [n for n in r["notifications"] if n["severity"] == "info" and n["code"] == code]


class DiscoverTests(unittest.TestCase):
    def test_basic_live_format(self):
        u = S + "TW_2026-12-31.pdf"
        r = run([li(u, "Thursday, December 31, 2026")], {u: pdf("a" * 64, "THURSDAY, 12/31")})
        self.assertEqual(r["page_status"], "ok")
        self.assertEqual([(p["service_date"], p["mode"]) for p in r["publish"]], [("2026-12-31", "pdf")])
        self.assertEqual(issues(r), [])

    def test_eb_wb_split(self):
        e, w = S + "TW_2026-12-30_EB.pdf", S + "TW_2026-12-30_WB.pdf"
        r = run([li(e, "Wednesday, December 30, 2026 | Eastbound"), li(w, "Wednesday, December 30, 2026 | Westbound")],
                {e: pdf("e" * 64, "WEDNESDAY, 12/30", ["eastbound"]), w: pdf("w" * 64, "WEDNESDAY, 12/30", ["westbound"])})
        self.assertEqual(r["groups"][0]["status"], "split_by_direction")
        self.assertEqual(sorted((p["url"], p["mode"], tuple(p["directions"])) for p in r["publish"]),
                         [(e, "pdf", ("eastbound",)), (w, "pdf", ("westbound",))])
        self.assertEqual(issues(r), [])

    def test_revision_listed_beside_original(self):
        o, v = S + "TW_2026-12-29.pdf", S + "TW_2026-12-29_Rev1.pdf"
        r = run([li(o, "Tuesday, December 29, 2026"), li(v, "Tuesday, December 29, 2026")],
                {o: pdf("1" * 64, "TUESDAY, 12/29"), v: pdf("2" * 64, "TUESDAY, 12/29")})
        self.assertEqual([p["url"] for p in r["publish"]], [v])
        self.assertTrue(infos(r, "revision_superseded"))
        self.assertEqual(issues(r), [])

    def test_revision_replaces_original_between_runs(self):
        o, v = S + "TW_2026-12-29.pdf", S + "TW_2026-12-29_Rev1.pdf"
        r1 = run([li(o, "Tuesday, December 29, 2026")], {o: pdf("1" * 64, "TUESDAY, 12/29")})
        r2 = run([li(v, "Tuesday, December 29, 2026")], {v: pdf("2" * 64, "TUESDAY, 12/29")}, prev=r1["state"],
                 now=NOW + dt.timedelta(hours=1))
        ch = {(c["change"], c["url"]) for c in r2["changes"]}
        self.assertIn(("new", v), ch)
        self.assertIn(("replaced", o), ch)
        self.assertEqual([p["url"] for p in r2["publish"]], [v])
        self.assertEqual(issues(r2), [])

    def test_in_place_content_change(self):
        u = S + "TW_2026-12-31.pdf"
        r1 = run([li(u, "Thursday, December 31, 2026")], {u: pdf("a" * 64, "THURSDAY, 12/31")})
        r2 = run([li(u, "Thursday, December 31, 2026")], {u: pdf("b" * 64, "THURSDAY, 12/31")}, prev=r1["state"])
        self.assertEqual([c["change"] for c in r2["changes"]], ["content_changed"])
        self.assertEqual(r2["publish"][0]["sha256"], "b" * 64)

    def test_404_first_and_second_run(self):
        u = S + "TW_2026-12-31.pdf"
        f = {u: {"status": 404, "kind": "html", "error": None}}
        r1 = run([li(u, "Thursday, December 31, 2026")], f)
        self.assertEqual(r1["items"][0]["status"], "fetch_failed")
        self.assertEqual(issues(r1, "fetch_failed"), [])              # one failure: no issue yet
        self.assertEqual([(p["service_date"], p["mode"]) for p in r1["publish"]], [("2026-12-31", "alert_only")])
        r2 = run([li(u, "Thursday, December 31, 2026")], f, prev=r1["state"])
        self.assertEqual(len(issues(r2, "fetch_failed")), 1)          # second failure in a row: issue
        r3 = run([li(u, "Thursday, December 31, 2026")], {u: pdf("a" * 64, "THURSDAY, 12/31")}, prev=r2["state"])
        self.assertEqual(r3["publish"][0]["mode"], "pdf")
        self.assertEqual(r3["state"]["fetch_fail_runs"], {})

    def test_html_instead_of_pdf(self):
        u = S + "TW_2026-12-31.pdf"
        r = run([li(u, "Thursday, December 31, 2026")], {u: {"status": 200, "kind": "html", "sha256": "h" * 64}})
        self.assertEqual(r["items"][0]["status"], "not_pdf")
        self.assertEqual(r["publish"][0]["mode"], "alert_only")
        self.assertEqual(len(issues(r, "not_pdf")), 1)

    def test_listed_special_is_regular_timetable_by_text_hash(self):
        # the 2026-11-30 / 2026-12-04 case: a 1-page PDF whose page text equals page 1 of the timetable
        u = "https://www.drpa.org/PATCOschedules/2026-11-30.pdf"
        r = run([li(u, "Monday, November 30, 2026")], {u: pdf("c" * 64, None, pts=["reg-p1"])},
                now=at("2026-11-29T13:00:00-05:00"), cfg={"regular_page_text_sha": ["reg-p1", "reg-p2"]})
        self.assertEqual(r["items"][0]["status"], "skip_regular_timetable")
        self.assertEqual(r["items"][0]["regular_reason"], "pdf_content")
        self.assertEqual(r["publish"], [])
        self.assertTrue(infos(r, "regular_timetable_listed"))

    def test_listed_link_is_the_base_timetable(self):
        r = run([li(TT_OLD, "Monday, December 28, 2026")])
        self.assertEqual(r["items"][0]["status"], "skip_regular_timetable")
        self.assertEqual(r["items"][0]["regular_reason"], "is_base_timetable_link")
        self.assertEqual(r["publish"], [])

    def test_normal_schedule_text(self):
        r = run(['<LI>Normal Schedule in effect for Monday, 12/28 <A HREF="%s">(PDF)</A>' % (S + "x.pdf")])
        self.assertEqual(r["publish"], [])

    def test_withdrawn_before_its_date(self):
        # the first run without the file CARRIES it (page authoritative, issue wd:); the second
        # withdraws it; the issue stays open while the date is today or later, then closes by itself
        u = S + "TW_2026-12-31.pdf"
        r1 = run([li(u, "Thursday, December 31, 2026")], {u: pdf("a" * 64, "THURSDAY, 12/31")})
        r2 = run(["<LI>None at this time."], prev=r1["state"], now=NOW + dt.timedelta(hours=1))
        self.assertEqual((r2["page_status"], r2["authoritative"]), ("ok_empty", True))
        self.assertEqual(r2["changes"], [])
        self.assertEqual([(p["url"], p["mode"], p["carried"]) for p in r2["publish"]],
                         [(u, "pdf", {"reason": "withdrawal_pending", "missing_runs": 1})])
        wd = issues(r2, "withdrawn")
        self.assertEqual([n["key"] for n in wd], ["wd:" + u])
        self.assertIn("still published this run", wd[0]["message"])
        self.assertIn("removed if it is still missing on the next run", wd[0]["message"])
        self.assertEqual(r2["state"]["withdraw_pending"], {u: 1})
        r3 = run(["<LI>None at this time."], prev=r2["state"], now=NOW + dt.timedelta(hours=2))
        self.assertEqual(r3["page_status"], "ok_empty")
        self.assertEqual([c["change"] for c in r3["changes"]], ["withdrawn"])
        wd = issues(r3, "withdrawn")
        self.assertEqual([n["key"] for n in wd], ["wd:" + u])        # same key: one GitHub issue
        self.assertIn("removed from the feed", wd[0]["message"])
        self.assertNotIn("still published", wd[0]["message"])
        self.assertEqual(r3["publish"], [])
        self.assertEqual(r3["state"]["withdrawn"], {u: {"service_date": "2026-12-31", "others": [], "missing_runs": 2}})
        self.assertEqual(r3["state"]["withdraw_pending"], {})
        r4 = run(["<LI>None at this time."], prev=r3["state"], now=NOW + dt.timedelta(hours=3))
        self.assertEqual([n["key"] for n in issues(r4, "withdrawn")], ["wd:" + u])
        self.assertEqual(r4["publish"], [])
        r5 = run(["<LI>None at this time."], prev=r4["state"], now=at("2027-01-01T10:00:00-05:00"))
        self.assertEqual(issues(r5, "withdrawn"), [])
        self.assertEqual(r5["state"]["withdrawn"], {})

    def test_withdrawal_relisted_next_run_changes_nothing(self):
        u = S + "TW_2026-12-27.pdf"
        f = {u: pdf("a" * 64, "SUNDAY, 12/27")}
        r1 = run([li(u, "Sunday, December 27, 2026")], f)
        r2 = run(["<LI>None at this time."], f, prev=r1["state"], now=NOW + dt.timedelta(hours=1))
        self.assertEqual((r2["page_status"], r2["authoritative"]), ("ok_empty", True))
        self.assertEqual([p["carried"]["reason"] for p in r2["publish"]], ["withdrawal_pending"])
        r3 = run([li(u, "Sunday, December 27, 2026")], f, prev=r2["state"], now=NOW + dt.timedelta(hours=2))
        self.assertEqual(r3["page_status"], "ok")
        self.assertEqual(r3["changes"], [])
        self.assertEqual(issues(r3, "withdrawn"), [])
        self.assertEqual(r3["state"]["withdraw_pending"], {})
        self.assertEqual([p["url"] for p in r3["publish"]], [u])
        self.assertNotIn("carried", r3["publish"][0])

    def test_withdrawal_needs_consecutive_runs_and_survives_an_outage(self):
        u = S + "TW_2026-12-27.pdf"
        f = {u: pdf("a" * 64, "SUNDAY, 12/27")}
        r1 = run([li(u, "Sunday, December 27, 2026")], f)
        r2 = run(["<LI>None at this time."], f, prev=r1["state"], now=NOW + dt.timedelta(hours=1))
        r3 = run(["<LI>None at this time."], f, prev=r2["state"], now=NOW + dt.timedelta(hours=2), heading="Other")
        self.assertEqual(r3["page_status"], "no_special_heading")    # not understood: the count is carried
        self.assertEqual(r3["state"]["withdraw_pending"], {u: 1})
        self.assertEqual(r3["publish"], [])
        r4 = run(["<LI>None at this time."], f, prev=r3["state"], now=NOW + dt.timedelta(hours=3))
        self.assertEqual(r4["page_status"], "ok_empty")
        self.assertEqual([c["change"] for c in r4["changes"]], ["withdrawn"])

    def test_replaced_by_revision_is_not_a_withdrawal(self):
        u, u2 = S + "TW_2026-12-27.pdf", S + "TW_2026-12-27_ver1.pdf"
        f = {u: pdf("a" * 64, "SUNDAY, 12/27"), u2: pdf("b" * 64, "SUNDAY, 12/27")}
        r1 = run([li(u, "Sunday, December 27, 2026")], f)
        r2 = run([li(u2, "Sunday, December 27, 2026")], f, prev=r1["state"], now=NOW + dt.timedelta(hours=1))
        self.assertEqual(r2["page_status"], "ok")
        self.assertIn("replaced", [c["change"] for c in r2["changes"]])
        self.assertEqual(issues(r2, "withdrawn"), [])
        self.assertEqual([(p["url"], "carried" in p) for p in r2["publish"]], [(u2, False)])

    def test_section_cut_short_is_not_a_withdrawal(self):
        # an <hr>, a sub-heading or a bold label inside the section cuts the scan short; the later
        # items are still linked on the page: carried (outside_section), page authoritative, issue page:section_changed
        u1, u2 = S + "TW_2026-12-26.pdf", S + "TW_2026-12-27.pdf"
        f = {u1: pdf("a" * 64, "SATURDAY, 12/26"), u2: pdf("b" * 64, "SUNDAY, 12/27")}
        r1 = run([li(u1, "Saturday, December 26, 2026"), li(u2, "Sunday, December 27, 2026")], f)
        for cut in ("<hr>", "</UL><H3>Trackwork</H3><UL>", "<LI><B>UPDATED:</B>"):
            r2 = run([li(u1, "Saturday, December 26, 2026"), cut + li(u2, "Sunday, December 27, 2026")
                      if cut.startswith("<LI>") is False else cut + ' <A HREF="%s">Sunday, December 27, 2026</A>' % u2],
                     f, prev=r1["state"], now=NOW + dt.timedelta(hours=1))
            self.assertEqual((r2["page_status"], r2["authoritative"]), ("ok", True), cut)
            self.assertEqual(r2["changes"], [])
            self.assertEqual([n["key"] for n in issues(r2)], ["page:section_changed"], cut)
            self.assertEqual([(p["url"], p.get("carried")) for p in r2["publish"]],
                             [(u1, None), (u2, {"reason": "outside_section", "missing_runs": 1})], cut)
            msg = issues(r2)[0]["message"]
            self.assertIn("STILL PUBLISHED", msg)
            self.assertIn("--suppress-file", msg)
            self.assertIn(u2, r2["state"]["items"])

    def test_dated_pdf_outside_the_section_raises_an_issue(self):
        u1, u3 = S + "TW_2026-12-26.pdf", S + "TW_2027-01-03.pdf"
        f = {u1: pdf("a" * 64, "SATURDAY, 12/26")}
        r = run([li(u1, "Saturday, December 26, 2026"), '<hr>' + li(u3, "Sunday, January 3, 2027")], f)
        self.assertEqual(r["page_status"], "ok")
        self.assertEqual([n["key"] for n in issues(r)], ["outside:" + u3])
        self.assertEqual([p["url"] for p in r["publish"]], [u1])
        r2 = run([li(u1, "Saturday, December 26, 2026")], f)          # the regular page: no such issue
        self.assertEqual(issues(r2), [])

    def test_bad_port_href_is_no_link(self):
        # a non-numeric port used to crash the live fetch layer
        self.assertIsNone(P.resolve_href(PAGE_URL, "http://www.ridepatco.org:8o/schedules/TW_2026-12-28.pdf"))
        r = run([li("http://www.ridepatco.org:8o/schedules/TW_2026-12-28.pdf", "Monday, December 28, 2026")])
        self.assertEqual([n["code"] for n in issues(r)], ["dated_item_without_link"])
        g = F.get_upgraded("http://www.ridepatco.org:8o/x.pdf",
                           get=lambda *a, **k: self.fail("no request may be made for an unusable URL"))
        self.assertIsNone(g["status"])
        self.assertIn("unusable URL", g["error"])

    def test_none_at_this_time(self):
        r = run(["<LI>None at this time.", "<UL>"])
        self.assertEqual(r["page_status"], "ok_empty")
        self.assertTrue(r["authoritative"])
        self.assertEqual(r["notifications"], [])

    def test_new_timetable_url(self):
        r1 = run(["<LI>None at this time."])
        self.assertEqual(issues(r1), [])                              # first run: just learns the URL
        r2 = run(["<LI>None at this time."], prev=r1["state"], tt="../pdf/PATCO_Timetable_2027-01-04.pdf",
                 eff="1/4/2027")
        self.assertEqual([n["code"] for n in issues(r2)], ["base_timetable_changed"])
        r3 = run(["<LI>None at this time."], prev=r2["state"], tt="../pdf/PATCO_Timetable_2027-01-04.pdf",
                 eff="1/4/2027")
        self.assertEqual(issues(r3), [])                              # raised once

    def test_new_host_without_and_with_hold(self):
        u = "https://schedules.example.org/TW_2026-12-31.pdf"
        f = {u: pdf("a" * 64, "THURSDAY, 12/31")}
        r = run([li(u, "Thursday, December 31, 2026")], f)
        self.assertEqual(len(issues(r, "new_host")), 1)
        self.assertEqual(r["publish"][0]["url"], u)                   # default: follow it, but tell the owner
        r2 = run([li(u, "Thursday, December 31, 2026")], f, prev=r["state"])
        self.assertEqual(issues(r2, "new_host"), [])                  # host now known
        rh = run([li(u, "Thursday, December 31, 2026")], f, cfg={"hold_new_hosts": True})
        self.assertEqual(rh["items"][0]["status"], "hold_new_host")
        self.assertEqual(rh["publish"], [])

    def test_date_conflict_title_vs_text_vs_filename(self):
        u = S + "TW_2026-12-30.pdf"
        f = {u: pdf("a" * 64, "WEDNESDAY, 1/6")}
        r = run([li(u, "Thursday, December 31, 2026")], f)
        self.assertEqual(r["items"][0]["status"], "date_conflict_alert_only")
        self.assertEqual([(p["service_date"], p["mode"]) for p in r["publish"]], [("2026-12-31", "alert_only")])
        self.assertEqual(len(issues(r, "date_conflict")), 1)
        rh = run([li(u, "Thursday, December 31, 2026")], f, cfg={"date_conflict_policy": "hold"})
        self.assertEqual(rh["items"][0]["status"], "hold_date_conflict")
        self.assertEqual(rh["publish"], [])
        self.assertEqual(len(issues(rh, "date_conflict")), 1)

    def test_title_backed_by_filename_wins_over_link_text_typo(self):
        u = S + "TW_2026-12-30.pdf"
        r = run([li(u, "Thursday, December 31, 2026")], {u: pdf("a" * 64, "WEDNESDAY, 12/30")})
        self.assertEqual(r["publish"][0]["service_date"], "2026-12-30")
        self.assertTrue(infos(r, "date_minor_disagreement"))

    def test_new_year_inference(self):
        u = S + "TW_2027-01-01.pdf"
        r = run([li(u, "Friday, 1/1")], {u: pdf("a" * 64, "FRIDAY, 1/1")}, now=at("2026-12-30T09:00:00-05:00"))
        self.assertEqual(r["publish"][0]["service_date"], "2027-01-01")
        d, _ = P.parse_text_date("FRIDAY, 1/1", dt.date(2026, 12, 30))
        self.assertEqual(d, dt.date(2027, 1, 1))
        d, _ = P.parse_text_date("THURSDAY, 12/31", dt.date(2027, 1, 2))   # just after New Year: look back
        self.assertEqual(d, dt.date(2026, 12, 31))

    def test_weekday_typo(self):
        d, info = P.parse_text_date("SUNDAYY, 1/3", dt.date(2026, 12, 30))
        self.assertEqual(d, dt.date(2027, 1, 3))
        self.assertFalse(info.get("weekday_mismatch"))

    def test_unrecognized_page_three_runs(self):
        u = S + "TW_2026-12-31.pdf"
        r = run([li(u, "Thursday, December 31, 2026")], {u: pdf("a" * 64, "THURSDAY, 12/31")})
        st = r["state"]
        for n in (1, 2, 3):
            r = run(["<LI>whatever"], prev=st, heading="Service Information")
            st = r["state"]
            self.assertEqual(r["page_status"], "no_special_heading")
            self.assertFalse(r["authoritative"])
            self.assertEqual(r["changes"], [])                        # nothing withdrawn on a page we do not understand
            self.assertIn(u, st["items"])                             # last good items carried forward
            self.assertEqual(bool(issues(r, "page_unrecognized")), n >= 3)

    def test_advisory_link(self):
        u, n = S + "TW_2026-12-27.pdf", "https://www.ridepatco.org/news/Service-Advisory.html"
        r = run([li(u, "Sunday, December 27, 2026", ' | <B>Service Advisory:</B> <A HREF="%s">Delays</A>' % n)],
                {u: pdf("a" * 64, "SUNDAY, 12/27"), n: {"status": 200, "kind": "html"}})
        self.assertEqual(len(r["publish"]), 1)
        self.assertEqual(r["publish"][0]["url"], u)
        self.assertEqual([a["url"] for a in r["publish"][0]["advisory"]], [n])

    def test_news_only_dated_item(self):
        n = "https://www.ridepatco.org/news/PATCO-Service-Will-End-Early.html"
        r = run([li(n, "Sunday, December 27, 2026")], {n: {"status": 200, "kind": "html", "sha256": "n" * 64}})
        self.assertEqual([(p["service_date"], p["mode"]) for p in r["publish"]], [("2026-12-27", "alert_only")])

    def test_undated_item(self):
        u = S + "Holiday.pdf"
        r = run([li(u, "Holiday Service")])
        self.assertEqual(r["items"][0]["status"], "undated")
        self.assertEqual(len(issues(r, "undated_item")), 1)
        self.assertEqual(r["publish"], [])

    def test_filename_date_alone_is_not_trusted(self):
        u = S + "2026-12-28_modified.pdf"
        r = run([li(u, "Modified Schedule")])
        self.assertEqual(r["items"][0]["status"], "undated")
        self.assertEqual(r["publish"], [])

    def test_two_different_documents_one_date(self):
        a, b = S + "2026-12-28_day.pdf", S + "2026-12-28_night.pdf"
        r = run([li(a, "Monday, December 28, 2026 | daytime"), li(b, "Monday, December 28, 2026 | overnight")],
                {a: pdf("1" * 64, "MONDAY, 12/28"), b: pdf("2" * 64, "MONDAY, 12/28")})
        self.assertEqual(r["groups"][0]["status"], "multiple_documents")
        self.assertEqual({p["mode"] for p in r["publish"]}, {"alert_only"})
        self.assertEqual(len(issues(r, "multiple_documents")), 1)

    def test_same_bytes_on_two_hosts(self):
        a, b = S + "TW_2026-12-28.pdf", "https://www.drpa.org/PATCOschedules/TW_2026-12-28.pdf"
        r = run([li(a, "Monday, December 28, 2026"), li(b, "Monday, December 28, 2026")],
                {a: pdf("1" * 64, "MONDAY, 12/28"), b: pdf("1" * 64, "MONDAY, 12/28")})
        self.assertEqual(len(r["publish"]), 1)
        self.assertEqual(r["publish"][0]["mode"], "pdf")

    def test_past_dates_not_published(self):
        u = S + "TW_2026-12-24.pdf"
        r = run([li(u, "Thursday, December 24, 2026")], {u: pdf("a" * 64, "THURSDAY, 12/24")})
        self.assertEqual(r["publish"], [])

    def test_drpa_temporary_site_layout(self):
        html = b"""<html><body><section><div><p><strong>SPECIAL SCHEDULES</strong></p>
        <p><a href="assets/files/TW_2025-06-19.pdf">Thursday, June 19, 2025</a></p>
        <p><a href="assets/files/TW_2025-06-20.pdf">Friday, June 20, 2025</a></p></div></section>
        <section><p><strong>TIMETABLE</strong></p><a href="assets/files/PATCO_Timetable_2025-04-03.pdf">PATCO Timetable</a>
        </section></body></html>"""
        r = P.discover(html, "https://www.drpa.org/patco/schedules.html", at("2025-06-18T14:00:00-04:00"), {}, None, CFG)
        self.assertEqual(r["page_status"], "ok")
        self.assertEqual([(p["service_date"], p["url"]) for p in r["publish"]],
                         [("2025-06-19", "https://www.drpa.org/patco/assets/files/TW_2025-06-19.pdf"),
                          ("2025-06-20", "https://www.drpa.org/patco/assets/files/TW_2025-06-20.pdf")])
        # the section runs on into the TIMETABLE block here (bold inside <p> is an item label, not a heading);
        # the undated timetable link is recognised as the base timetable, not as an undated special
        self.assertEqual(r["base_timetable"]["links"],
                         ["https://www.drpa.org/patco/assets/files/PATCO_Timetable_2025-04-03.pdf"])
        self.assertEqual(issues(r), [])

    def test_2018_layout(self):
        html = b"""<html><body><table><tr><td><H2><B>Special Schedule(s)</H2></B>
        <p><b>Sunday, 12/9 | Westbound 9:00P-12:00A</b><br>[ <a href='../publish/library/PATCO_SpecialSchedule_2018-12-9.pdf'>View Special Schedule Departures (PDF)</a> ]
        <p><b>Monday, 12/10 | 12:10A-12:37A</b><br>[ <a href='../publish/library/PATCO_SpecialSchedule_2018-12-9_night.pdf'>View Special Schedule Departures (PDF)</a> ]
        </td></tr><tr><td><hr></td></tr></table></body></html>"""
        r = P.discover(html, PAGE_URL, at("2018-12-07T12:00:00-05:00"), {}, None, CFG)
        self.assertEqual(r["page_status"], "ok")
        self.assertEqual([i["service_date"] for i in r["items"]], ["2018-12-09", "2018-12-10"])


class FetchGuardTests(unittest.TestCase):
    def test_check_host_rejects(self):
        for u in ("http://127.0.0.1/x.pdf", "http://169.254.169.254/latest/meta-data/", "http://10.1.2.3/x.pdf",
                  "http://[::1]/x.pdf", "ftp://www.ridepatco.org/x.pdf", "https://www.ridepatco.org:8443/x.pdf",
                  "file:///etc/passwd"):
            with self.assertRaises(F.FetchError, msg=u):
                F._check_host(u)

    def test_sniff(self):
        self.assertEqual(F.sniff(b"%PDF-1.7\n..."), "pdf")
        self.assertEqual(F.sniff(b"\xff\xd8\xff\xe0JFIF"), "image")
        self.assertEqual(F.sniff(b"\x89PNG\r\n\x1a\n...."), "image")
        self.assertEqual(F.sniff(b"  <!DOCTYPE html><html>"), "html")
        self.assertEqual(F.sniff(b"\x00\x01\x02"), "other")

    def test_pdf_meta_subprocess_title_typo(self):
        import fitz
        d = tempfile.mkdtemp(prefix="disc_ut_")
        self.addCleanup(shutil.rmtree, d, True)
        p = os.path.join(d, "t.pdf")
        doc = fitz.open()
        pg = doc.new_page()
        pg.insert_text((72, 72), "PATCO SPECIAL SCHEDULE")
        pg.insert_text((72, 96), "SUNDAYY, 1/3")
        pg.insert_text((72, 120), "To Lindenwold")
        doc.save(p)
        m = F.pdf_meta(p)
        self.assertNotIn("meta_error", m)
        self.assertEqual(m["title"], "SUNDAYY, 1/3")
        self.assertEqual(m["directions"], ["eastbound"])
        cwd = os.getcwd()
        try:                                                          # regression: relative path, child cwd is "/"
            os.chdir(d)
            self.assertEqual(F.pdf_meta("t.pdf").get("title"), "SUNDAYY, 1/3")
        finally:
            os.chdir(cwd)
        m2 = F.pdf_meta(os.path.join(d, "missing.pdf"))
        self.assertIn("meta_error", m2)                               # child failure is reported, not raised


# ============================================================================================ URL encoding
LIB = "https://www.ridepatco.org/publish/library/"
SPACE_NAMES = ["Westbound template 6-29-Night.pdf", "independenceSchedules_9_3_4-of-july _Part1.pdf",
               "independenceSchedules_9_3_4-of-july _Part2.pdf", "Patco_SpecialSchedules_holidays 2.pdf",
               "Patco_SpecialSchedules_holidays 3.pdf"]
WAYBACK_PAGES = common.WAYBACK_PAGES        # the schedules page as archived 2015 to 2026 (141 copies)


def archived_pages():
    """(file name, bytes) of every archived schedules page, in file-name (= capture time) order."""
    with tarfile.open(WAYBACK_PAGES, "r:gz") as tf:
        return sorted((os.path.basename(m.name), tf.extractfile(m).read()) for m in tf.getmembers() if m.isfile())


class UrlEncodingTests(unittest.TestCase):
    def test_raw_spaces_archived_2018_2019(self):
        for name in SPACE_NAMES:
            u = P.resolve_href(PAGE_URL, "../publish/library/" + name)
            self.assertEqual(u, LIB + name.replace(" ", "%20"))
            self.assertEqual(P.filename_of(u), name)                  # filename (dates, stems) unchanged
            self.assertEqual(P.stem_and_rev(u), P.stem_and_rev(LIB + name))
            self.assertEqual(P.filename_date(u), P.filename_date(LIB + name))
            self.assertEqual(P.norm_url(u), P.norm_url(LIB + name))
            self.assertEqual(P.url_key(LIB + name), u)                # stored raw keys map to the encoded key

    def test_already_encoded_and_idempotent(self):
        cases = [LIB + "Westbound%20template%206-29-Night.pdf", LIB + "a%2fb%2Fc.pdf", LIB + "50%25off.pdf",
                 "https://www.ridepatco.org/x.pdf?a=1&b=c%20d#p=2", PAGE_URL, TT_OLD_ABS]
        for u in cases:
            self.assertEqual(P.safe_url(u), u, u)                     # clean URLs are left exactly as they are
        weird = [LIB + "a b.pdf", LIB + "50%off.pdf", LIB + "%zz.pdf", LIB + "x%2.pdf", LIB + "M\u00e4rz \u2013 1.pdf",
                 "https://b\u00fccher.example/\u00fc?q=\u00fc b#\u00fc", LIB + "a|b{c}^`.pdf", LIB + "a\\b.pdf",
                 "https://www.ridepatco.org/x y.pdf?a b=c d"]
        for u in weird:
            once = P.safe_url(u)
            self.assertEqual(P.safe_url(once), once, u)               # idempotent
            self.assertTrue(once.isascii() and " " not in once, once)
            self.assertEqual(P.norm_url(once), P.norm_url(u), u)      # raw and encoded compare equal
        self.assertEqual(P.safe_url(LIB + "50%off.pdf"), LIB + "50%25off.pdf")     # lone % -> %25
        self.assertEqual(P.safe_url(LIB + "x%2.pdf"), LIB + "x%252.pdf")

    def test_non_ascii(self):
        self.assertEqual(P.safe_url(LIB + "Fahrplan_M\u00e4rz.pdf"), LIB + "Fahrplan_M%C3%A4rz.pdf")
        self.assertEqual(P.safe_url("https://b\u00fccher.example/a.pdf"), "https://xn--bcher-kva.example/a.pdf")
        self.assertEqual(P.safe_url("https://www.ridepatco.org/x.pdf?n=\u00fc b"),
                         "https://www.ridepatco.org/x.pdf?n=%C3%BC%20b")
        self.assertEqual(P.filename_of(P.safe_url(LIB + "Fahrplan_M\u00e4rz.pdf")), "Fahrplan_M\u00e4rz.pdf")

    def test_browser_like_resolution(self):
        self.assertEqual(P.resolve_href(PAGE_URL, "..\\publish\\library\\TW_2026-12-31.pdf"), LIB + "TW_2026-12-31.pdf")
        self.assertEqual(P.resolve_href(PAGE_URL, " ../publish/library/TW_2026-\n12-31.pdf\t"), LIB + "TW_2026-12-31.pdf")
        self.assertEqual(P.resolve_href(PAGE_URL, "TW_2026-12-31.pdf?x=a\\b"),
                         "https://www.ridepatco.org/schedules/TW_2026-12-31.pdf?x=a%5Cb")   # query: encoded, not /

    def test_request_line_construction(self):
        for name in SPACE_NAMES + ["Fahrplan_M\u00e4rz.pdf"]:
            raw = LIB + name
            ok, err = F.request_line_ok(raw)
            self.assertFalse(ok, raw)                                 # what the first discovery code handed to http.client
            self.assertTrue(err.startswith(("InvalidURL", "UnicodeEncodeError")), err)
            self.assertEqual(F.request_line_ok(P.safe_url(raw)), (True, None))
            urllib.request.Request(P.safe_url(raw))                   # builds without raising

    def test_mixed_case_extension(self):
        u1, u2 = S + "TW_2026-12-31.Pdf", S + "TW_2026-12-30_Rev1.PDF"
        self.assertEqual((P.url_kind_hint(u1), P.url_kind_hint(u2)), ("pdf", "pdf"))
        self.assertEqual(P.stem_and_rev(u2), ("tw_2026-12-30", 1))
        r = run([li(u1, "Thursday, December 31, 2026"), li(u2, "Wednesday, December 30, 2026")])
        self.assertEqual(P.candidate_urls(page([li(u1, "x"), li(u2, "y")]), PAGE_URL)[0], sorted([u1, u2]))
        self.assertEqual([(p["service_date"], p["mode"]) for p in r["publish"]],
                         [("2026-12-30", "alert_only"), ("2026-12-31", "alert_only")])       # unfetched: alert only
        r = run([li(u1, "Thursday, December 31, 2026")], {u1: pdf("a" * 64, "THURSDAY, 12/31")})
        self.assertEqual(r["publish"][0]["mode"], "pdf")

    def test_space_href_in_discover_and_files_keyed_either_way(self):
        name = "Westbound template 12-31-Night.pdf"
        enc = S + name.replace(" ", "%20")
        for files in ({S + name: pdf("a" * 64, "THURSDAY, 12/31")}, {enc: pdf("a" * 64, "THURSDAY, 12/31")}):
            r = run([li(name, "Thursday, December 31, 2026")], files)
            self.assertEqual(r["items"][0]["url"], enc)
            self.assertEqual(r["items"][0]["href"], name)
            self.assertEqual(r["publish"][0]["mode"], "pdf")          # metadata found under either key
            self.assertEqual(P.candidate_urls(page([li(name, "x")]), PAGE_URL)[0], [enc])

    def test_raw_and_encoded_href_for_one_date_dedupe(self):
        name = "TW 2026-12-31.pdf"
        r = run([li(name, "Thursday, December 31, 2026"), li(name.replace(" ", "%20"), "Thursday, December 31, 2026")],
                {S + name: pdf("a" * 64, "THURSDAY, 12/31")})
        self.assertEqual(len(r["publish"]), 1)
        self.assertEqual(r["groups"][0]["status"], "single")
        self.assertEqual([d["why"] for d in r["groups"][0]["duplicates"]], ["same_url"])
        self.assertEqual(infos(r, "revision_superseded"), [])        # a duplicate URL is not a "revision"
        self.assertEqual(issues(r), [])

    def test_state_written_with_raw_keys_still_matches(self):
        name = "Westbound template 12-31-Night.pdf"
        enc, raw = S + name.replace(" ", "%20"), S + name
        f = {enc: pdf("a" * 64, "THURSDAY, 12/31")}
        r1 = run([li(name, "Thursday, December 31, 2026")], f)
        st = json.loads(json.dumps(r1["state"]))
        st["items"] = {raw: v for v in st["items"].values()}                  # as the first discovery code stored it
        st["fetch_fail_runs"] = {raw: 1}
        r2 = run([li(name, "Thursday, December 31, 2026")], f, prev=st)
        self.assertEqual(r2["changes"], [])                                   # not new, not withdrawn/replaced
        self.assertEqual(list(r2["state"]["items"]), [enc])
        self.assertEqual(r2["state"]["fetch_fail_runs"], {})
        # a failing URL keeps counting across the key change
        st["fetch_fail_runs"] = {raw: 1}
        r3 = run([li(name, "Thursday, December 31, 2026")], {enc: {"status": 404, "kind": "html"}}, prev=st)
        self.assertEqual(r3["state"]["fetch_fail_runs"], {enc: 2})
        self.assertEqual(len(issues(r3, "fetch_failed")), 1)
        # a timetable URL stored raw is still "known": no base_timetable_changed issue
        tt_raw = "../pdf/PATCO Timetable 2027-01-04.pdf"
        r4 = run(["<LI>None at this time."], tt=tt_raw)
        st4 = json.loads(json.dumps(r4["state"]))
        st4["known_timetables"] = ["https://www.ridepatco.org/pdf/PATCO Timetable 2027-01-04.pdf"]
        st4["base_timetable"]["links"] = list(st4["known_timetables"])
        r5 = run(["<LI>None at this time."], prev=st4, tt=tt_raw)
        self.assertEqual(issues(r5), [])
        self.assertEqual(infos(r5, "base_timetable_text_changed"), [])

    @unittest.skipUnless(os.path.isfile(WAYBACK_PAGES), "archived snapshots not present")
    def test_identity_on_every_archived_candidate_url(self):
        changed, n = set(), 0
        for fn, body in archived_pages():
            if fn.endswith(".html"):
                pg = P.scan_page(body, PAGE_URL)
                hrefs = [ln["href"] for s in pg["sections"] for it in s["items"] for ln in it["links"]]
                hrefs += [x["href"] for x in pg["timetable_links"]]
                for h in hrefs:
                    h = (h or "").strip()
                    if not h or h.startswith(("#", "mailto:", "tel:", "javascript:")):
                        continue
                    n += 1
                    if P.resolve_href(PAGE_URL, h) != P.urljoin(PAGE_URL, h):   # the first discovery code used plain urljoin
                        changed.add(P.filename_of(P.urljoin(PAGE_URL, h)))
        self.assertEqual(n, 445)                                      # every href in 141 snapshots was checked
        self.assertEqual(sorted(changed), sorted(SPACE_NAMES))        # only the five raw-space hrefs change


# --------------------------------------------------------------------------------- fake transport for safe_get
class _Resp:
    def __init__(self, status, headers, body):
        self.status, self.headers, self._b = status, headers, io.BytesIO(body)

    def read(self, n=-1):
        return self._b.read(n)


class LoopbackOpener:
    """Stands in for urllib's opener inside safe_get: sends the request safe_get built (its selector and headers,
    through http.client's own validation) to the test server on 127.0.0.1 instead of the named host."""

    def __init__(self, port, https_fail_hosts=(), status_for=None):
        self.port, self.https_fail, self.seen, self.status_for = port, set(https_fail_hosts), [], status_for or {}

    def open(self, req, timeout=None):
        self.seen.append(req.full_url)
        s = urlsplit(req.full_url)
        if s.scheme == "https" and s.hostname in self.https_fail:
            raise urllib.error.URLError("simulated TLS failure")
        if req.full_url in self.status_for:
            raise urllib.error.HTTPError(req.full_url, self.status_for[req.full_url], "x",
                                         http.client.HTTPMessage(), io.BytesIO(b""))
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("GET", req.selector, headers=dict(req.header_items()))
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
        if resp.status >= 300:
            raise urllib.error.HTTPError(req.full_url, resp.status, resp.reason, resp.headers, io.BytesIO(body))
        return _Resp(resp.status, resp.headers, body)


_REAL_GAI = socket.getaddrinfo


def _fake_gai(host, port, *a, **k):
    if host in ("127.0.0.1", "localhost"):
        return _REAL_GAI(host, port, *a, **k)
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]   # a public address; no DNS


class _Handler(http.server.SimpleHTTPRequestHandler):
    paths = []

    def do_GET(self):
        _Handler.paths.append(self.path)
        if self.path.startswith("/redir"):
            self.send_response(302)
            self.send_header("Location", "/publish/library/Westbound template 6-29-Night.pdf")   # raw space
            self.end_headers()
            return
        super().do_GET()

    def log_message(self, *a):
        pass


def make_pdf(path, title):
    import fitz
    doc = fitz.open()
    pg = doc.new_page()
    pg.insert_text((72, 72), "PATCO SPECIAL SCHEDULE")
    pg.insert_text((72, 96), title)
    pg.insert_text((72, 120), "To Lindenwold")
    pg.insert_text((72, 144), "To Philadelphia")
    doc.save(path)


class LoopbackServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = tempfile.mkdtemp(prefix="disc_srv_")
        os.makedirs(os.path.join(cls.root, "publish", "library"))
        cls.names = ["Westbound template 6-29-Night.pdf", "Fahrplan_M\u00e4rz.pdf", "TW_2026-12-31.pdf"]
        for n in cls.names:
            make_pdf(os.path.join(cls.root, "publish", "library", n), "THURSDAY, 12/31")
        cls.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0),
                                                  functools.partial(_Handler, directory=cls.root))
        cls.port = cls.srv.server_address[1]
        cls.th = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.th.start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        shutil.rmtree(cls.root, True)

    def setUp(self):
        _Handler.paths = []

    def test_plain_urllib_raw_fails_encoded_works(self):
        base = "http://127.0.0.1:%d/publish/library/" % self.port      # loopback only, outside safe_get
        for n in self.names[:2]:
            with self.assertRaises((http.client.InvalidURL, UnicodeEncodeError)):
                urllib.request.urlopen(base + n, timeout=5)
            r = urllib.request.urlopen(P.safe_url(base + n), timeout=5)
            self.assertEqual(r.status, 200)
            self.assertTrue(r.read().startswith(b"%PDF"))
        self.assertEqual(_Handler.paths, ["/publish/library/Westbound%20template%206-29-Night.pdf",
                                          "/publish/library/Fahrplan_M%C3%A4rz.pdf"])

    def test_safe_get_encodes_url_and_redirect_location(self):
        op = LoopbackOpener(self.port)
        with mock.patch.object(F.socket, "getaddrinfo", _fake_gai):
            r = F.safe_get(LIB + self.names[0], opener=op)
            self.assertEqual((r["status"], r["error"]), (200, None))
            self.assertTrue(r["body"].startswith(b"%PDF"))
            r2 = F.safe_get("https://www.ridepatco.org/redir", opener=op)
        self.assertEqual((r2["status"], r2["error"]), (200, None))
        self.assertEqual(r2["final_url"], LIB + "Westbound%20template%206-29-Night.pdf")
        self.assertEqual(_Handler.paths, ["/publish/library/Westbound%20template%206-29-Night.pdf", "/redir",
                                          "/publish/library/Westbound%20template%206-29-Night.pdf"])

    def test_fetch_file_space_url_cache_rekey_conditional_get_and_handoff(self):
        d = tempfile.mkdtemp(prefix="disc_cache_")
        self.addCleanup(shutil.rmtree, d, True)
        op = LoopbackOpener(self.port)
        get = lambda u, h, http_hosts=(): F.safe_get(u, h, http_hosts=http_hosts, opener=op)   # noqa: E731
        raw = LIB + self.names[0]
        enc = P.safe_url(raw)
        with mock.patch.object(F.socket, "getaddrinfo", _fake_gai):
            c = F.Cache(d)
            rec = F.fetch_file(raw, c, "2026-12-26T10:00:00-05:00", F.DEFAULT_KNOWN, get)
            self.assertEqual((rec["status"], rec["kind"], rec["url"]), (200, "pdf", enc))
            self.assertEqual(rec["meta"]["title"], "THURSDAY, 12/31")
            # an index written by the first discovery code kept the raw URL as its key
            c.idx = {raw: dict(c.idx[enc], url=raw)}
            c.save()
            c2 = F.Cache(d)
            self.assertEqual(list(c2.idx), [enc])
            rec2 = F.fetch_file(raw, c2, "2026-12-26T11:00:00-05:00", F.DEFAULT_KNOWN, get)
        self.assertEqual(rec2["status"], 304)                         # If-Modified-Since was sent and honoured
        fe = F.files_entry(rec2, c2)
        self.assertTrue(os.path.isabs(fe["local_path"]) and os.path.exists(fe["local_path"]))
        r = P.discover(page([li("../publish/library/" + self.names[0], "Thursday, December 31, 2026")]), PAGE_URL,
                       NOW, {enc: fe}, None, CFG)
        p = r["publish"][0]
        self.assertEqual((p["url"], p["mode"], p["local_path"], p["final_url"]), (enc, "pdf", fe["local_path"], enc))


class HttpUpgradeTests(unittest.TestCase):
    def fake_get(self, ok_https=True, https_status=200, http_status=200):
        calls = []

        def get(url, headers=None, http_hosts=()):
            calls.append((url, sorted(http_hosts)))
            if url.startswith("https://"):
                if not ok_https:
                    raise OSError("simulated TLS failure")
                return {"status": https_status, "final_url": url, "headers": {}, "body": b"%PDF-1.4", "hops": [],
                        "error": None}
            return {"status": http_status, "final_url": url, "headers": {}, "body": b"%PDF-1.4", "hops": [],
                    "error": None}
        return get, calls

    def test_https_form(self):
        self.assertEqual(F.https_form("http://www.ridepatco.org/a%20b.pdf?x=1"), "https://www.ridepatco.org/a%20b.pdf?x=1")
        self.assertEqual(F.https_form("http://www.ridepatco.org:80/a.pdf"), "https://www.ridepatco.org/a.pdf")
        self.assertEqual(F.https_form("https://www.ridepatco.org/a.pdf"), "https://www.ridepatco.org/a.pdf")

    def test_http_link_tried_as_https_first(self):
        get, calls = self.fake_get()
        r = F.get_upgraded("http://www.ridepatco.org/publish/library/a b.pdf", None, F.DEFAULT_KNOWN, get)
        self.assertEqual(calls[0][0], "https://www.ridepatco.org/publish/library/a%20b.pdf")
        self.assertEqual((len(calls), r["status"], r["http_fallback"]), (1, 200, False))

    def test_http_fallback_only_for_known_host(self):
        get, calls = self.fake_get(ok_https=False)
        r = F.get_upgraded("http://www.drpa.org/PATCOschedules/x.pdf", None, F.DEFAULT_KNOWN, get)
        self.assertEqual([c[0] for c in calls], ["https://www.drpa.org/PATCOschedules/x.pdf",
                                                 "http://www.drpa.org/PATCOschedules/x.pdf"])
        self.assertEqual((r["status"], r["http_fallback"], len(r["attempts"])), (200, True, 2))
        get, calls = self.fake_get(ok_https=False)
        r = F.get_upgraded("http://schedules.example.org/x.pdf", None, F.DEFAULT_KNOWN, get)
        self.assertEqual([c[0] for c in calls], ["https://schedules.example.org/x.pdf"])   # no plain http
        self.assertIsNone(r["status"])
        self.assertIn("not in the known-hosts list", r["error"])
        get, calls = self.fake_get(https_status=404)                   # https 404 on a known host: try http
        r = F.get_upgraded("http://ridepatco.org/x.pdf", None, F.DEFAULT_KNOWN, get)
        self.assertEqual((len(calls), r["status"], r["http_fallback"]), (2, 200, True))
        get, calls = self.fake_get()
        r = F.get_upgraded("https://www.ridepatco.org/x.pdf", None, F.DEFAULT_KNOWN, get)
        self.assertEqual(len(calls), 1)                                # https link: one attempt, no fallback

    def test_safe_get_refuses_plain_http_hops_to_unknown_hosts(self):
        class Never:
            def open(self, req, timeout=None):
                raise AssertionError("must not be called")
        with mock.patch.object(F.socket, "getaddrinfo", _fake_gai):
            r = F.safe_get("http://www.ridepatco.org/x.pdf", opener=Never())          # default: https only
            self.assertIn("plain http", r["error"])

            class Redir:
                def __init__(self, loc):
                    self.loc, self.n = loc, 0

                def open(self, req, timeout=None):
                    self.n += 1
                    h = http.client.HTTPMessage()
                    h["Location"] = self.loc
                    raise urllib.error.HTTPError(req.full_url, 302, "Found", h, io.BytesIO(b""))
            r = F.safe_get("http://www.ridepatco.org/x.pdf", http_hosts=F.DEFAULT_KNOWN,
                           opener=Redir("http://elsewhere.example/x.pdf"))
            self.assertIn("plain http to elsewhere.example refused", r["error"])
            r = F.safe_get("https://www.ridepatco.org/x.pdf", http_hosts=F.DEFAULT_KNOWN,
                           opener=Redir("http://www.ridepatco.org/x.pdf"))
            self.assertEqual(r["error"], "https->http redirect refused")   # never downgraded, even for known hosts


# --------------------------------------------------------------------------------- the shared date rule
REF = dt.date(2026, 12, 20)
A, B, C = dt.date(2026, 12, 24), dt.date(2026, 12, 25), dt.date(2026, 12, 26)


def t_title(d):
    return "%s, %d/%d" % (d.strftime("%A").upper(), d.month, d.day)


def t_link(d):
    return "%s, %s %d, %d" % (d.strftime("%A"), d.strftime("%B"), d.day, d.year)


def t_file(d):
    return "https://www.ridepatco.org/schedules/TW_%s.pdf" % d.isoformat()


def oracle(T, L, F_, policy):
    """The owner's rule restated independently of patco_dates."""
    if T is None and L is None:
        return "undated", None
    if T is not None and T == L:
        return ("agreed" if F_ in (None, T) else "agreed_majority"), T
    if T is not None and T == F_:
        return ("agreed" if L is None else "agreed_majority"), T
    if L is not None and L == F_:
        return ("agreed" if T is None else "agreed_majority"), L
    if sum(x is not None for x in (T, L, F_)) == 1:
        return "single_source", T or L
    if L is not None and policy == "alert_link_date":
        return "conflict_alert_only", L
    return "conflict_hold", None


ARCHIVED_7 = [  # (ref, url, link text, item text, page date) - every archived item whose filename date != page date
    ("2018-12-09", LIB + "PATCO_SpecialSchedule_Eastbound_2018-12-9.pdf",
     "Monday, 12/10 | Eastbound ONLY from 12:10A-12:37A [ ]", "2018-12-10"),
    ("2018-12-16", LIB + "PATCO_SpecialSchedule_Eastbound_2018-12-16-17.pdf",
     "Monday, 12/17 | Eastbound Only from 12:10A-12:37A [ ]", "2018-12-17"),
    ("2018-12-29", LIB + "PATCO_SpecialSchedule_Eastbound_2018-12-30.pdf",
     "Monday, 12/31 | Eastbound ONLY from 12:13A-12:40A [ ]", "2018-12-31"),
    ("2018-12-29", LIB + "PATCO_SPECIALSCHEDULES_NYE-2018_1-1.pdf",
     "Tuesday, 1/1 | Eastbound and Westbound All Day [ ]", "2019-01-01"),
    ("2019-03-04", LIB + "PATCO_Timetable_2019-02-18.pdf",
     "Normal Schedule in effect for Monday, March 4 [ ] [ ]", "2019-03-04"),
    ("2019-11-14", LIB + "2019-11-3-morningowl.pdf",
     "Thursday, 11/14 | Eastbound ONLY from 12:11A-12:38A [ ]", "2019-11-14"),
    ("2020-09-18", LIB + "2020_9-19_nightmorningowl_trackworkschedule_platform.pdf",
     "Friday, 9/18 | Eastbound & Westbound from 10:13PM-1:08AM [ ]", "2020-09-18"),
]
LINK_2018 = "View Special Schedule Departures (PDF)"


class DateRuleTests(unittest.TestCase):
    def test_truth_table_all_64_combinations_both_policies(self):
        vals = [None, A, B, C]
        n = 0
        for T, L, F_ in itertools.product(vals, vals, vals):
            for policy in ("alert_link_date", "hold"):
                r = PD.decide_service_date(t_title(T) if T else None, t_link(L) if L else None,
                                           t_file(F_) if F_ else None, REF, policy=policy)
                st, sd = oracle(T, L, F_, policy)
                msg = (T, L, F_, policy, r["status"], r["service_date"])
                self.assertEqual((r["status"], r["service_date"]), (st, sd.isoformat() if sd else None), msg)
                self.assertEqual(r["trip_updates_allowed"], st in ("agreed", "agreed_majority", "single_source"), msg)
                self.assertEqual(r["action"], {"conflict_alert_only": "alert_only", "conflict_hold": "hold",
                                               "undated": "hold"}.get(st, "publish"), msg)
                self.assertEqual(r["notify"], st in ("undated", "conflict_alert_only", "conflict_hold") or
                                 (st == "agreed_majority" and "pdf_title" in r["dissent"]), msg)
                self.assertEqual(r["sources"], {k: v.isoformat() for k, v in
                                                (("pdf_title", T), ("link_text", L), ("filename", F_)) if v}, msg)
                n += 1
        self.assertEqual(n, 128)

    def test_named_cases(self):
        d = PD.decide_service_date
        r = d(t_title(A), t_link(A), t_file(B), REF)                  # title + link agree, filename differs
        self.assertEqual((r["status"], r["service_date"], r["basis"], r["notify"]),
                         ("agreed_majority", "2026-12-24", ["pdf_title", "link_text"], False))
        self.assertEqual([(n["code"], n["severity"]) for n in r["notes"]], [("filename_date_differs", "info")])
        r = d(t_title(A), t_link(B), t_file(A), REF)                  # title + filename agree, link differs
        self.assertEqual((r["service_date"], [n["code"] for n in r["notes"]]), ("2026-12-24", ["link_date_differs"]))
        r = d(t_title(A), t_link(B), t_file(B), REF)                  # link + filename agree, title differs
        self.assertEqual((r["status"], r["service_date"], r["trip_updates_allowed"], r["notify"]),
                         ("agreed_majority", "2026-12-25", True, True))
        self.assertEqual([(n["code"], n["severity"]) for n in r["notes"]], [("title_date_differs", "issue")])
        r = d(t_title(A), None, None, REF)
        self.assertEqual((r["status"], r["service_date"], r["basis"]), ("single_source", "2026-12-24", ["pdf_title"]))
        r = d(None, t_link(A), "Holiday.pdf", REF)
        self.assertEqual((r["status"], r["service_date"], r["basis"]), ("single_source", "2026-12-24", ["link_text"]))
        r = d(None, "Holiday Service", t_file(A), REF)                # filename only: never counts
        self.assertEqual((r["status"], r["service_date"], r["action"], r["notify"]), ("undated", None, "hold", True))
        self.assertEqual(r["notes"][0]["code"], "filename_only")
        r = d(None, None, None, REF)
        self.assertEqual((r["status"], r["notes"][0]["code"]), ("undated", "no_date"))
        r = d(t_title(A), t_link(B), t_file(C), REF)                  # nothing agrees: alert only on the link date
        self.assertEqual((r["status"], r["service_date"], r["action"], r["trip_updates_allowed"]),
                         ("conflict_alert_only", "2026-12-25", "alert_only", False))
        r = d(t_title(A), t_link(B), t_file(C), REF, policy="hold")
        self.assertEqual((r["status"], r["service_date"], r["action"]), ("conflict_hold", None, "hold"))
        r = d(t_title(A), None, t_file(B), REF)                       # title vs filename, no page date: held
        self.assertEqual((r["status"], r["service_date"], r["notes"][0]["code"]),
                         ("conflict_hold", None, "conflict_without_link_date"))
        with self.assertRaises(ValueError):
            d(None, None, None, REF, policy="publish_anyway")
        with self.assertRaises(TypeError):
            d(A, None, None, REF)                                     # dates are not accepted: pass the title text

    def test_item_text_stands_in_for_an_undated_link_text(self):
        r = PD.decide_service_date(None, LINK_2018, LIB + "PATCO_SpecialSchedule_2018-12-9.pdf", dt.date(2018, 12, 7),
                                   item_text="Sunday, 12/9 | Westbound 9:00P-12:00A")
        self.assertEqual((r["status"], r["service_date"], r["basis"], r["page_text_source"]),
                         ("agreed", "2018-12-09", ["item_text", "filename"], "item_text"))

    def test_seven_archived_items_with_filename_date_differing(self):
        for ref, url, label, page_date in ARCHIVED_7:
            rd = dt.date.fromisoformat(ref)
            pd_ = dt.date.fromisoformat(page_date)
            r = PD.decide_service_date(None, LINK_2018, url, rd, item_text=label)       # no PDF bytes archived
            self.assertEqual((r["status"], r["service_date"], r["trip_updates_allowed"], r["action"]),
                             ("conflict_alert_only", page_date, False, "alert_only"), url)
            r = PD.decide_service_date(t_title(pd_), LINK_2018, url, rd, item_text=label)  # title agrees with page
            self.assertEqual((r["status"], r["service_date"], r["trip_updates_allowed"], r["notify"]),
                             ("agreed_majority", page_date, True, False), url)
            self.assertEqual([n["code"] for n in r["notes"]], ["filename_date_differs"], url)
            fd = PD.filename_date(url)
            r = PD.decide_service_date(t_title(fd), LINK_2018, url, rd, item_text=label)   # title agrees with file
            ok_title = PD.parse_text_date(t_title(fd), rd)[0] == fd
            if ok_title:
                self.assertEqual((r["status"], r["service_date"], r["dissent"]),
                                 ("agreed_majority", fd.isoformat(), ["item_text"]), url)

    def test_year_rollover(self):
        r = PD.decide_service_date("FRIDAY, 1/1", "Friday, January 1", "TW_2027-01-01.pdf", dt.date(2026, 12, 30))
        self.assertEqual((r["status"], r["service_date"]), ("agreed", "2027-01-01"))
        r = PD.decide_service_date("THURSDAY, 12/31", "Thursday, 12/31", None, dt.date(2027, 1, 2))
        self.assertEqual(r["service_date"], "2026-12-31")
        # an aware UTC datetime is read in New York: 2027-01-01 03:00Z is still 2026-12-31 there
        r = PD.decide_service_date("FRIDAY, 1/1", None, None, dt.datetime(2027, 1, 1, 3, 0, tzinfo=dt.timezone.utc))
        self.assertEqual((r["ref_date"], r["service_date"]), ("2026-12-31", "2027-01-01"))
        r = PD.decide_service_date(None, "Tuesday, 1/1 | Eastbound and Westbound All Day", None, dt.date(2018, 12, 29))
        self.assertEqual(r["service_date"], "2019-01-01")
        r = PD.decide_service_date("MONDAY, 3/1", None, None, dt.date(2026, 12, 20))   # 2027-03-01 is a Monday...
        self.assertEqual(r["service_date"], "2027-03-01")                              # ...71 days ahead: in window
        r = PD.decide_service_date("SUNDAY, 6/6", None, None, dt.date(2026, 12, 20))   # 2027-06-06 is too far ahead
        self.assertEqual((r["status"], [n["code"] for n in r["notes"]]), ("undated", ["date_out_of_window", "no_date"]))

    def test_weekday_typos_and_mismatch(self):
        for title, ref, want in (("SUNDAYY, 1/3", dt.date(2026, 12, 30), "2027-01-03"),
                                 ("Tueday, 12/29", dt.date(2026, 12, 26), "2026-12-29"),
                                 ("THURS. 12/31", dt.date(2026, 12, 26), "2026-12-31"),
                                 ("Wedneday, 12/30", dt.date(2026, 12, 26), "2026-12-30")):
            r = PD.decide_service_date(title, None, None, ref)
            self.assertEqual((r["service_date"], r["notes"][0]["code"]), (want, "title_only"), title)
            self.assertFalse(r["found"]["pdf_title"]["weekday_mismatch"], title)
        # a title weekday that matches its date in no nearby year is not used; link + filename then decide
        r = PD.decide_service_date("SATURDAY, 12/24", t_link(A), t_file(A), REF)
        self.assertEqual((r["status"], r["service_date"], r["basis"]), ("agreed", "2026-12-24", ["link_text", "filename"]))
        self.assertEqual([(n["code"], n["severity"]) for n in r["notes"]], [("title_weekday_mismatch", "issue")])
        # a link-text weekday mismatch keeps the date (info only)
        r = PD.decide_service_date(None, "Friday, December 24, 2026", None, REF)
        self.assertEqual((r["service_date"], r["notes"][0]["code"]), ("2026-12-24", "link_weekday_mismatch"))

    def test_pure_and_deterministic(self):
        args = (t_title(A), t_link(B), t_file(C), dt.datetime(2026, 12, 20, 9, tzinfo=PD.TZ))
        self.assertEqual(json.dumps(PD.decide_service_date(*args), sort_keys=True),
                         json.dumps(PD.decide_service_date(*args), sort_keys=True))
        self.assertIs(P.parse_text_date, PD.parse_text_date)          # discovery uses the shared code
        self.assertIs(P._choose_year, PD.choose_year)
        self.assertIs(P.filename_date, PD.filename_date)


# --------------------------------------------------------------------------------- discovery with the new rule
class DiscoverWithDateRuleTests(unittest.TestCase):
    def test_link_and_filename_outvote_the_title(self):
        u = S + "TW_2026-12-31.pdf"
        r = run([li(u, "Thursday, December 31, 2026")], {u: pdf("a" * 64, "WEDNESDAY, 12/30")})
        self.assertEqual(r["items"][0]["status"], "ok_title_disagrees")
        self.assertEqual([(p["service_date"], p["mode"], p["trip_updates_allowed"]) for p in r["publish"]],
                         [("2026-12-31", "pdf", True)])
        self.assertEqual(len(issues(r, "title_date_differs")), 1)

    def test_untitled_pdf_with_link_and_filename_disagreeing(self):
        u = S + "TW_2026-12-30.pdf"
        r = run([li(u, "Thursday, December 31, 2026")], {u: pdf("a" * 64, None)})
        self.assertEqual(r["items"][0]["status"], "date_conflict_alert_only")
        self.assertEqual([(p["service_date"], p["mode"], p["alert_only_reason"]) for p in r["publish"]],
                         [("2026-12-31", "alert_only", "date_conflict_alert_only")])
        self.assertEqual(len(issues(r, "date_conflict")), 1)
        rh = run([li(u, "Thursday, December 31, 2026")], {u: pdf("a" * 64, None)}, cfg={"date_conflict_policy": "hold"})
        self.assertEqual((rh["items"][0]["status"], rh["publish"]), ("hold_date_conflict", []))

    def test_title_vs_filename_without_page_date_is_held(self):
        u = S + "TW_2026-12-30.pdf"
        r = run([li(u, "Special Schedule (PDF)")], {u: pdf("a" * 64, "THURSDAY, 12/31")})
        self.assertEqual((r["items"][0]["status"], r["publish"]), ("hold_date_conflict", []))
        self.assertEqual(len(issues(r, "date_conflict")), 1)

    def test_2018_item_title_agrees_with_label_filename_differs(self):
        url = "../publish/library/PATCO_SpecialSchedule_Eastbound_2018-12-9.pdf"
        abs_ = LIB + "PATCO_SpecialSchedule_Eastbound_2018-12-9.pdf"
        html = ("""<html><body><table><tr><td><H2><B>Special Schedule(s)</H2></B>
        <p><b>Monday, 12/10 | Eastbound ONLY from 12:10A-12:37A</b><br>[ <a href='%s'>%s</a> ]
        </td></tr><tr><td><hr></td></tr></table></body></html>""" % (url, LINK_2018)).encode()
        now = at("2018-12-09T14:58:18-05:00")
        r = P.discover(html, PAGE_URL, now, {abs_: pdf("a" * 64, "MONDAY, 12/10", ["eastbound"])}, None, CFG)
        it = r["items"][0]
        self.assertEqual((it["status"], it["service_date"], it["date_decision"]["status"]),
                         ("ok", "2018-12-10", "agreed_majority"))
        self.assertEqual([(p["service_date"], p["mode"]) for p in r["publish"]], [("2018-12-10", "pdf")])
        self.assertTrue(infos(r, "date_minor_disagreement"))
        self.assertEqual(issues(r), [])
        r = P.discover(html, PAGE_URL, now, {}, None, CFG)            # no bytes (the backtest case)
        self.assertEqual((r["items"][0]["status"], r["items"][0]["date_decision"]["status"]),
                         ("unfetched", "conflict_alert_only"))
        self.assertEqual([(p["service_date"], p["mode"]) for p in r["publish"]], [("2018-12-10", "alert_only")])

    def test_pdf_meta_failure_is_not_an_untitled_pdf(self):
        # seen in a live run: the metadata child failed, so the title was unknown, not absent
        u = S + "TW_2026-12-31.pdf"
        bad = {u: {"status": 200, "kind": "pdf", "sha256": "a" * 64, "bytes": 100, "meta_error": "exit 1: no such file"}}
        r1 = run([li(u, "Thursday, December 31, 2026")], bad)
        self.assertEqual(r1["items"][0]["status"], "pdf_meta_failed")
        self.assertEqual([(p["mode"], p["alert_only_reason"], p["trip_updates_allowed"]) for p in r1["publish"]],
                         [("alert_only", "pdf_meta_failed", False)])
        self.assertEqual(issues(r1, "pdf_meta_failed"), [])           # first run: retried next run, no issue yet
        r2 = run([li(u, "Thursday, December 31, 2026")], bad, prev=r1["state"])
        self.assertEqual(len(issues(r2, "pdf_meta_failed")), 1)
        r3 = run([li(u, "Thursday, December 31, 2026")], {u: pdf("a" * 64, "THURSDAY, 12/31")}, prev=r2["state"])
        self.assertEqual((r3["items"][0]["status"], r3["publish"][0]["mode"], r3["state"]["fetch_fail_runs"]),
                         ("ok", "pdf", {}))

    def test_handoff_shape_split_revision_and_multi(self):
        e, w = S + "TW_2026-12-30_EB.pdf", S + "TW_2026-12-30_WB.pdf"
        o, v = S + "TW_2026-12-29.pdf", S + "TW_2026-12-29_Rev1.pdf"
        a, b = S + "2026-12-28_day.pdf", S + "2026-12-28_night.pdf"
        files = {e: dict(pdf("e" * 64, "WEDNESDAY, 12/30", ["eastbound"]), local_path="/abs/e.pdf", final_url=e),
                 w: pdf("w" * 64, "WEDNESDAY, 12/30", ["westbound"]),
                 o: pdf("1" * 64, "TUESDAY, 12/29"), v: pdf("2" * 64, "TUESDAY, 12/29"),
                 a: pdf("3" * 64, "MONDAY, 12/28"), b: pdf("4" * 64, "MONDAY, 12/28")}
        r = run([li(e, "Wednesday, December 30, 2026 | Eastbound"), li(w, "Wednesday, December 30, 2026 | Westbound"),
                 li(o, "Tuesday, December 29, 2026"), li(v, "Tuesday, December 29, 2026"),
                 li(a, "Monday, December 28, 2026 | daytime"), li(b, "Monday, December 28, 2026 | overnight")], files)
        need = {"service_date", "url", "href", "final_url", "sha256", "bytes", "http_status", "kind", "stale",
                "meta_error", "local_path", "link_text", "label", "title", "mode", "trip_updates_allowed",
                "alert_only_reason", "status", "status_group", "group_status", "directions", "date", "date_sources",
                "advisory", "change"}
        for p in r["publish"]:
            self.assertEqual(set(p), need)
        bd = {x["service_date"]: x for x in r["publish_by_date"]}
        self.assertEqual(sorted(bd), ["2026-12-28", "2026-12-29", "2026-12-30"])
        s = bd["2026-12-30"]
        self.assertEqual((s["mode"], s["trip_updates_allowed"], s["group"]["status"]), ("pdf", True, "split_by_direction"))
        self.assertEqual(s["group"]["directions"], {e: ["eastbound"], w: ["westbound"]})
        self.assertEqual([f["local_path"] for f in s["files"]], ["/abs/e.pdf", None])
        rv = bd["2026-12-29"]
        self.assertEqual((rv["group"]["status"], [f["url"] for f in rv["files"]]), ("single", [v]))
        self.assertEqual(rv["group"]["revisions"], [{"url": o, "rev": 0, "superseded_by": v}])
        self.assertEqual(rv["group"]["revision_chosen"], [{"url": v, "stem": "tw_2026-12-29", "rev": 1}])
        m = bd["2026-12-28"]
        self.assertEqual((m["mode"], m["trip_updates_allowed"], m["alert_only_reasons"], m["group"]["status"]),
                         ("alert_only", False, ["multiple_documents"], "multiple_documents"))
        self.assertEqual(r["handoff_schema"], "patco-discovery-handoff-1")

    def test_new_host_held_file_is_listed_as_unpublished(self):
        e, w = S + "TW_2026-12-30_EB.pdf", "https://schedules.example.org/TW_2026-12-30_WB.pdf"
        r = run([li(e, "Wednesday, December 30, 2026"), li(w, "Wednesday, December 30, 2026")],
                {e: pdf("e" * 64, "WEDNESDAY, 12/30", ["eastbound"]), w: pdf("w" * 64, "WEDNESDAY, 12/30", ["westbound"])},
                cfg={"hold_new_hosts": True})
        g = r["publish_by_date"][0]["group"]
        self.assertEqual((g["status"], g["unpublished"]), ("split_by_direction", [{"url": w, "status": "hold_new_host"}]))

    def test_discover_is_deterministic(self):
        u = S + "TW_2026-12-31.pdf"
        a1 = run([li(u, "Thursday, December 31, 2026")], {u: pdf("a" * 64, "THURSDAY, 12/31")})
        a2 = run([li(u, "Thursday, December 31, 2026")], {u: pdf("a" * 64, "THURSDAY, 12/31")})
        self.assertEqual(json.dumps(a1, sort_keys=True), json.dumps(a2, sort_keys=True))


class CarryTrackedItemsTests(unittest.TestCase):
    """Tracked items are carried instead of freezing the feed. Sections: 1 which items are tracked, 2 carrying (the
    withdrawn issue, items outside the section, the suppress list), 3 the withdrawal counters, 4 a carried item whose
    date passes, 5 the outside:<url> rule, 6 URLs with ports, 7 the retired page statuses are gone."""
    U26, U27, U31 = S + "TW_2026-12-26.pdf", S + "TW_2026-12-27.pdf", S + "2026-12-31_NYE.pdf"
    T26, T27, T31 = "Saturday, December 26, 2026", "Sunday, December 27, 2026", "Thursday, December 31, 2026"

    def files(self):
        return {self.U26: pdf("6" * 64, "SATURDAY, 12/26"), self.U27: pdf("7" * 64, "SUNDAY, 12/27"),
                self.U31: pdf("1" * 64, "THURSDAY, 12/31")}

    def base(self, now=NOW):
        return run([li(self.U27, self.T27), li(self.U31, self.T31)], self.files(), now=now)

    def news(self, u, text="schedule"):
        return '<hr><P><B>News</B><BR>The <A HREF="%s">%s</A> has been cancelled.</P>' % (u, text)

    # ---------------------------------------------------------------- 1. tracked items
    def test_tracked_scope(self):
        far, edge = S + "TW_2027-01-03.pdf", S + "TW_2027-01-02.pdf"
        held = "https://schedules.example.org/TW_2026-12-29.pdf"
        f = dict(self.files(), **{far: pdf("3" * 64, "SUNDAY, 1/3"), edge: pdf("2" * 64, "SATURDAY, 1/2"),
                                  held: pdf("9" * 64, "TUESDAY, 12/29")})
        r1 = run([li(self.U26, self.T26), li(self.U27, self.T27), li(edge, "Saturday, January 2, 2027"),
                  li(far, "Sunday, January 3, 2027"), li(TT_OLD, "Monday, December 28, 2026"),
                  li(held, "Tuesday, December 29, 2026")], f, cfg={"hold_new_hosts": True})
        today = NOW.astimezone(P.TZ).date()
        self.assertEqual(sorted(P.tracked_items(r1["state"], today)), sorted([self.U26, self.U27, edge]))
        self.assertEqual(sorted(P.tracked_items(r1["state"], today, horizon_days=8)), sorted([self.U26, self.U27, edge, far]))
        # tomorrow: 12/26 is yesterday, no longer tracked
        self.assertNotIn(self.U26, P.tracked_items(r1["state"], today + dt.timedelta(days=1)))
        # everything gone: only the tracked ones are carried; the far-future one and the regular-timetable line are
        # dropped as before with an info note (no carry, no issue, no debounce)
        r2 = run(["<LI>None at this time."], f, prev=r1["state"], now=NOW + dt.timedelta(hours=1))
        self.assertEqual((r2["page_status"], r2["authoritative"]), ("ok_empty", True))
        self.assertEqual(sorted(p["url"] for p in r2["publish"]), sorted([self.U26, self.U27, edge]))
        self.assertTrue(all(p["carried"]["reason"] == "withdrawal_pending" for p in r2["publish"]))
        self.assertEqual(sorted(n["key"] for n in issues(r2)), sorted("wd:" + u for u in (self.U26, self.U27, edge)))
        ch = {c["url"]: c["change"] for c in r2["changes"]}
        self.assertEqual(ch.get(far), "withdrawn")
        wdi = {n["key"]: n["message"] for n in infos(r2, "withdrawn")}
        self.assertIn("beyond the 7-day horizon", wdi["wd:" + far])
        # the horizon is a cfg value (patco_hourly --horizon-days)
        r2b = run(["<LI>None at this time."], f, prev=r1["state"], now=NOW + dt.timedelta(hours=1),
                  cfg={"horizon_days": 8, "hold_new_hosts": True})
        self.assertIn(far, [p["url"] for p in r2b["publish"]])

    def test_regular_item_removed_is_not_frozen(self):
        # the drpa 2026-12-04 case: a listed regular timetable (never published) removed: info note only
        u = "https://www.drpa.org/PATCOschedules/2026-12-04.pdf"
        r1 = run([li(self.U27, self.T27), li(u, "Friday, December 4, 2026")],
                 dict(self.files(), **{u: pdf("c" * 64, None, pts=["reg-p1"])}),
                 now=at("2026-11-29T13:00:00-05:00"), cfg={"regular_page_text_sha": ["reg-p1"]})
        self.assertEqual(r1["items"][1]["status"], "skip_regular_timetable")
        r2 = run([li(self.U27, self.T27)], self.files(), prev=r1["state"], now=at("2026-11-29T14:00:00-05:00"),
                 cfg={"regular_page_text_sha": ["reg-p1"]})
        self.assertEqual((r2["page_status"], r2["authoritative"]), ("ok", True))
        self.assertEqual(issues(r2), [])
        self.assertEqual([c["change"] for c in r2["changes"]], ["withdrawn"])
        self.assertIn("not published", infos(r2, "withdrawn")[0]["message"])
        self.assertEqual(r2["state"]["withdraw_pending"], {})

    def test_state_without_handoff(self):
        # a state written by older code has no 'handoff': its publishable items stand in
        r1 = self.base()
        st = dict(r1["state"])
        st.pop("handoff")
        self.assertEqual(sorted(P.tracked_items(st, NOW.astimezone(P.TZ).date())), sorted([self.U27, self.U31]))
        r2 = run([li(self.U27, self.T27)], self.files(), prev=st, now=NOW + dt.timedelta(hours=1))
        self.assertEqual([(p["url"], p["mode"], p["carried"]["reason"]) for p in r2["publish"] if p.get("carried")],
                         [(self.U31, "pdf", "withdrawal_pending")])

    # ---------------------------------------------------------------- 2. carry
    def test_carried_entry_is_the_same_handoff(self):
        r1 = self.base()
        for fl in (self.files(), {self.U27: self.files()[self.U27]}):      # with and without fresh metadata
            r2 = run([li(self.U27, self.T27)], fl, prev=r1["state"], now=NOW + dt.timedelta(hours=1))
            a = [p for p in r1["publish"] if p["url"] == self.U31][0]
            b = [p for p in r2["publish"] if p["url"] == self.U31][0]
            self.assertEqual(b["carried"], {"reason": "withdrawal_pending", "missing_runs": 1})
            strip = lambda x: {k: v for k, v in x.items() if k not in ("change", "carried")}
            self.assertEqual(strip(a), strip(b))
            d31 = [d for d in r2["publish_by_date"] if d["service_date"] == "2026-12-31"][0]
            self.assertEqual((d31["mode"], d31["trip_updates_allowed"], d31["files"][0]["carried"]["reason"]),
                             ("pdf", True, "withdrawal_pending"))
            self.assertTrue(r2["authoritative"])

    def test_new_special_published_on_the_run_it_appears(self):
        r1 = run([li(self.U27, self.T27)], self.files())
        r2 = run([li(self.U26, self.T26)], self.files(), prev=r1["state"], now=NOW + dt.timedelta(hours=1))
        self.assertEqual([(p["url"], p.get("carried")) for p in r2["publish"]],
                         [(self.U26, None), (self.U27, {"reason": "withdrawal_pending", "missing_runs": 1})])
        self.assertEqual([c["change"] for c in r2["changes"]], ["new"])

    def test_withdrawn_issue_closes_when_relisted_or_another_file_covers_the_date(self):
        r1 = self.base()
        r2 = run([li(self.U27, self.T27)], self.files(), prev=r1["state"], now=NOW + dt.timedelta(hours=1))
        r3 = run([li(self.U27, self.T27)], self.files(), prev=r2["state"], now=NOW + dt.timedelta(hours=2))
        self.assertEqual([c["change"] for c in r3["changes"]], ["withdrawn"])
        self.assertEqual([n["key"] for n in issues(r3)], ["wd:" + self.U31])
        r4 = run([li(self.U27, self.T27)], self.files(), prev=r3["state"], now=NOW + dt.timedelta(hours=3))
        self.assertEqual([n["key"] for n in issues(r4)], ["wd:" + self.U31])      # stays open
        rev = S + "2026-12-31_NYE_r1.pdf"
        f = dict(self.files(), **{rev: pdf("r" * 64, "THURSDAY, 12/31")})
        r5 = run([li(self.U27, self.T27), li(rev, self.T31)], f, prev=r4["state"], now=NOW + dt.timedelta(hours=4))
        self.assertEqual(issues(r5), [])                                          # another file covers 12/31
        self.assertEqual(r5["state"]["withdrawn"], {})
        r5b = run([li(self.U27, self.T27), li(self.U31, self.T31)], self.files(), prev=r4["state"],
                  now=NOW + dt.timedelta(hours=4))
        self.assertEqual(issues(r5b), [])                                         # relisted
        self.assertEqual([p["url"] for p in r5b["publish"]], [self.U27, self.U31])

    def test_outside_section_carried_while_linked(self):
        r = self.base()
        for i in range(1, 4):
            r = run([li(self.U27, self.T27), self.news(self.U31)], self.files(), prev=r["state"],
                    now=NOW + dt.timedelta(hours=i))
            self.assertEqual((r["page_status"], r["authoritative"]), ("ok", True))
            self.assertEqual([(p["url"], p.get("carried")) for p in r["publish"]],
                             [(self.U27, None), (self.U31, {"reason": "outside_section", "missing_runs": i})])
            self.assertEqual([n["key"] for n in issues(r)], ["page:section_changed"])
            msg = issues(r)[0]["message"]
            self.assertIn("STILL PUBLISHED", msg)
            self.assertIn("suppress", msg)
            self.assertEqual(r["state"]["outside_runs"], {self.U31: i})
        # then gone from the page entirely: a withdrawal pending, then withdrawn
        r = run([li(self.U27, self.T27)], self.files(), prev=r["state"], now=NOW + dt.timedelta(hours=4))
        self.assertEqual([p.get("carried") for p in r["publish"] if p["url"] == self.U31],
                         [{"reason": "withdrawal_pending", "missing_runs": 1}])
        self.assertEqual([n["key"] for n in issues(r)], ["wd:" + self.U31])
        self.assertEqual(r["state"]["outside_runs"], {})
        r = run([li(self.U27, self.T27)], self.files(), prev=r["state"], now=NOW + dt.timedelta(hours=5))
        self.assertEqual([p["url"] for p in r["publish"]], [self.U27])

    def test_candidate_urls_and_fetch_layer_get_the_tracked_outside_url(self):
        r1 = self.base()
        html = page([li(self.U27, self.T27), self.news(self.U31)])
        today = NOW.astimezone(P.TZ).date()
        self.assertEqual(P.candidate_urls(html, PAGE_URL)[0], [self.U27])
        self.assertEqual(P.candidate_urls(html, PAGE_URL, r1["state"], today)[0], sorted([self.U27, self.U31]))
        self.assertEqual(P.candidate_urls(html, PAGE_URL, r1["state"], today, suppress_urls=[self.U31])[0], [self.U27])
        untracked = page([li(self.U27, self.T27), self.news(S + "TW_2027-01-03.pdf")])
        self.assertEqual(P.candidate_urls(untracked, PAGE_URL, r1["state"], today)[0], [self.U27])
        # live fetch layer: one (conditional) GET per candidate, the tracked outside URL included
        with tempfile.TemporaryDirectory() as d:
            pp = os.path.join(d, "page.html")
            with open(pp, "wb") as fh:
                fh.write(html)
            with open(os.path.join(d, "discover_state.json"), "w") as fh:
                json.dump(r1["state"], fh)
            got = []
            fm = self.files()

            def fake_fetch(u, cache, now_iso, known_hosts=None, get=None):
                got.append(u)
                m = fm.get(u) or {}
                return {"url": u, "status": 200, "final_url": u, "error": None, "attempts": [{}], "kind": "pdf",
                        "sha256": m.get("sha256"), "bytes": 100, "meta": {k: m.get(k) for k in (
                            "title", "title_text", "page_text_sha", "directions")}}
            ns = type("A", (), dict(state_dir=d, offline_page=pp, fetched_at=(NOW + dt.timedelta(hours=1)).isoformat(),
                                    page_url=PAGE_URL, known_hosts=None, cache_only=False, no_file_fetch=False,
                                    out=None, horizon_days=7, suppress_urls=[]))
            with mock.patch.object(F, "fetch_file", fake_fetch), mock.patch.object(F, "PAUSE", 0), \
                    mock.patch("sys.stdout", io.StringIO()):
                F.run(ns)
            self.assertIn(self.U31, got)
            with open(os.path.join(d, "discover_result.json")) as fh:
                res = json.load(fh)
            self.assertEqual([(p["url"], p["mode"], (p.get("carried") or {}).get("reason")) for p in res["publish"]],
                             [(self.U27, "pdf", None), (self.U31, "pdf", "outside_section")])

    def test_add_tracked_from_cache(self):
        r1 = self.base()
        with tempfile.TemporaryDirectory() as d:
            c = F.Cache(d)
            c.idx[P.url_key(self.U31)] = {"url": self.U31, "status": 200, "kind": "pdf", "sha256": "1" * 64,
                                          "meta": {"title": "THURSDAY, 12/31"}}
            files = {self.U27: self.files()[self.U27]}
            added = F.add_tracked_from_cache(files, c, r1["state"], NOW.astimezone(P.TZ).date(), 7)
            self.assertEqual(added, [self.U31])
            self.assertEqual((files[self.U31]["sha256"], files[self.U31]["title"]), ("1" * 64, "THURSDAY, 12/31"))

    def test_suppress_urls(self):
        r1 = self.base()
        sup = {"suppress_urls": [self.U31.replace("https://", "http://")]}            # compared with norm_url
        # listed and suppressed: not published, not carried, info note, page still understood
        r2 = run([li(self.U27, self.T27), li(self.U31, self.T31)], self.files(), prev=r1["state"],
                 now=NOW + dt.timedelta(hours=1), cfg=sup)
        self.assertEqual((r2["page_status"], r2["authoritative"]), ("ok", True))
        self.assertEqual([p["url"] for p in r2["publish"]], [self.U27])
        self.assertEqual({i["url"]: i["status"] for i in r2["items"]}[self.U31], "suppressed_by_owner")
        self.assertEqual([c["change"] for c in r2["changes"]], ["suppressed"])
        self.assertEqual(issues(r2), [])
        self.assertTrue(any("suppressed by the owner" in n["message"] for n in infos(r2, "suppressed_by_owner")))
        self.assertNotIn(self.U31, r2["state"]["handoff"])
        # carried (outside the section) then suppressed: dropped on that run
        r3 = run([li(self.U27, self.T27), self.news(self.U31)], self.files(), prev=r1["state"],
                 now=NOW + dt.timedelta(hours=1))
        self.assertEqual([p["url"] for p in r3["publish"] if p.get("carried")], [self.U31])
        r4 = run([li(self.U27, self.T27), self.news(self.U31)], self.files(), prev=r3["state"],
                 now=NOW + dt.timedelta(hours=2), cfg=sup)
        self.assertEqual([p["url"] for p in r4["publish"]], [self.U27])
        self.assertEqual(issues(r4), [])
        self.assertEqual(r4["state"]["outside_runs"], {})
        # pending withdrawal then suppressed: dropped at once, no wd: issue
        r5 = run([li(self.U27, self.T27)], self.files(), prev=r1["state"], now=NOW + dt.timedelta(hours=1))
        r6 = run([li(self.U27, self.T27)], self.files(), prev=r5["state"], now=NOW + dt.timedelta(hours=2), cfg=sup)
        self.assertEqual(([p["url"] for p in r6["publish"]], issues(r6)), ([self.U27], []))
        self.assertEqual(r6["state"]["withdraw_pending"], {})

    def test_load_suppress_file(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(F.load_suppress_file(os.path.join(d, "missing.json")), [])
            self.assertEqual(F.load_suppress_file(None), [])
            p = os.path.join(d, "s.json")
            with open(p, "w") as fh:
                json.dump([self.U31, " " + self.U31 + " ", ""], fh)
            self.assertEqual(F.load_suppress_file(p), [self.U31])
            for bad in ({"a": 1}, [1], "x"):
                with open(p, "w") as fh:
                    json.dump(bad, fh)
                with self.assertRaises(ValueError):
                    F.load_suppress_file(p)

    # ---------------------------------------------------------------- 3. counters
    def test_counter_resets_when_listed_on_a_nonauthoritative_run(self):
        u01 = S + "2027-01-01_NewYearsDay.pdf"
        f = dict(self.files(), **{u01: pdf("0" * 64, "FRIDAY, 1/1")})
        r1 = run([li(self.U27, self.T27), li(self.U31, self.T31), li(u01, "Friday, January 1, 2027")], f)
        r2 = run([li(self.U27, self.T27), li(u01, "Friday, January 1, 2027")], f, prev=r1["state"],
                 now=NOW + dt.timedelta(hours=1))
        self.assertEqual(r2["state"]["withdraw_pending"], {self.U31: 1})
        # 31 listed again on a page that is not understood (its end did not arrive): the count of 31 resets all the
        # same. (A dated line without a link next to linked items does not make the page not understood, so this
        # test uses a truncated page.)
        h3 = page([li(self.U27, self.T27), li(self.U31, self.T31), li(u01, "Friday, January 1, 2027")])
        h3 = h3[:h3.lower().rfind(b"</html>")]
        r3 = P.discover(h3, PAGE_URL, NOW + dt.timedelta(hours=2), f, r2["state"], dict(CFG, require_html_end=True))
        self.assertEqual(r3["page_status"], "truncated")
        self.assertFalse(r3["authoritative"])
        self.assertEqual(r3["state"]["withdraw_pending"], {})
        r4 = run([li(self.U27, self.T27), li(u01, "Friday, January 1, 2027")], f, prev=r3["state"],
                 now=NOW + dt.timedelta(hours=3))
        self.assertEqual([p.get("carried") for p in r4["publish"] if p["url"] == self.U31],
                         [{"reason": "withdrawal_pending", "missing_runs": 1}])     # not withdrawn yet

    def test_nonauthoritative_run_carries_counts_and_withdraws_nothing(self):
        r1 = self.base()
        r2 = run([li(self.U27, self.T27), self.news(self.U31)], self.files(), prev=r1["state"],
                 now=NOW + dt.timedelta(hours=1))
        r3 = run([li(self.U27, self.T27)], self.files(), prev=r2["state"], now=NOW + dt.timedelta(hours=2),
                 heading="Other")
        self.assertFalse(r3["authoritative"])
        self.assertEqual((r3["state"]["outside_runs"], r3["state"]["withdraw_pending"], r3["changes"]),
                         ({self.U31: 1}, {}, []))
        self.assertEqual(r3["state"]["handoff"], r2["state"]["handoff"])
        r4 = run([li(self.U27, self.T27), self.news(self.U31)], self.files(), prev=r3["state"],
                 now=NOW + dt.timedelta(hours=3))
        self.assertEqual([p.get("carried") for p in r4["publish"] if p["url"] == self.U31],
                         [{"reason": "outside_section", "missing_runs": 2}])

    # ---------------------------------------------------------------- 4. the date passes
    def test_carried_item_whose_date_passes(self):
        u01 = S + "2027-01-01_NewYearsDay.pdf"
        f = dict(self.files(), **{u01: pdf("0" * 64, "FRIDAY, 1/1")})
        for extra in ("", self.news(self.U31)):
            r1 = run([li(self.U31, self.T31), li(u01, "Friday, January 1, 2027")], f,
                     now=at("2026-12-31T22:30:00-05:00"))
            r2 = run([li(u01, "Friday, January 1, 2027"), extra], f, prev=r1["state"],
                     now=at("2026-12-31T23:30:00-05:00"))
            self.assertEqual([p["url"] for p in r2["publish"] if p.get("carried")], [self.U31])
            self.assertEqual(len(issues(r2)), 1)
            r3 = run([li(u01, "Friday, January 1, 2027"), extra], f, prev=r2["state"],
                     now=at("2027-01-01T00:30:00-05:00"))
            if extra:
                # still linked outside the section after midnight: carried through
                # yesterday like a listed file (its after-midnight trains keep their trip updates)
                self.assertEqual([(p["url"], (p.get("carried") or {}).get("reason")) for p in r3["publish"]],
                                 [(self.U31, "outside_section"), (u01, None)])
                self.assertEqual([n["key"] for n in issues(r3)], ["page:section_changed"])
                r3 = run([li(u01, "Friday, January 1, 2027"), extra], f, prev=r3["state"],
                         now=at("2027-01-02T00:30:00-05:00"))
                self.assertEqual([p["url"] for p in r3["publish"]], [u01])
                self.assertEqual(issues(r3), [])
                continue
            self.assertEqual([p["url"] for p in r3["publish"]], [u01])
            self.assertEqual(issues(r3), [])
            self.assertFalse([n for n in r3["notifications"] if "2026-12-31" in n["message"]
                              and "published" in n["message"].lower() and "no longer" not in n["message"]], extra)

    # ---------------------------------------------------------------- 5. outside:<url>
    def test_outside_rule(self):
        u03 = S + "TW_2027-01-03.pdf"
        r = run([li(self.U27, self.T27), "<hr>" + li(u03, "Sunday, January 3, 2027")], self.files())
        self.assertEqual([n["key"] for n in issues(r)], ["outside:" + u03])           # a new special after a cut
        quiet = ['<hr><P><A HREF="/pdf/Fare_Change_Notice.pdf">Fare changes effective January 1, 2027</A></P>',
                 '<hr><P>Archive: <A HREF="%s2025-12-31_NYE.pdf">New Year\'s Eve 2025 (12/31)</A></P>' % S,
                 '<hr><P>Archive: <A HREF="%sNYE.pdf">New Year\'s Eve schedule, 12/31</A></P>' % S,
                 '<hr><P><A HREF="http://ridepatco.org/schedules/TW_2026-12-27.pdf">Sunday (12/27)</A></P>',
                 '<hr><P><A HREF="../pdf/PATCO_Timetable_2027-01-04.pdf">New timetable 2027-01-04</A></P>',
                 '<hr><P><A HREF="%sTW_12-31.pdf">Thursday 12/31</A></P>' % S]
        for q in quiet:
            r = run([li(self.U27, self.T27), q], self.files())
            self.assertEqual([n["key"] for n in issues(r) if n["code"] == "special_link_outside_section"], [], q)
        # a carried URL raises page:section_changed, not outside:
        r1 = self.base()
        r2 = run([li(self.U27, self.T27), self.news(self.U31)], self.files(), prev=r1["state"],
                 now=NOW + dt.timedelta(hours=1))
        self.assertEqual([n["key"] for n in issues(r2)], ["page:section_changed"])
        # a suppressed one raises nothing
        r3 = run([li(self.U27, self.T27), "<hr>" + li(u03, "Sunday, January 3, 2027")], self.files(),
                 cfg={"suppress_urls": [u03]})
        self.assertEqual(issues(r3), [])

    # ---------------------------------------------------------------- 6. ports
    def test_ports(self):
        bad = (":+80", ":1_0", ":0", ":", ":65536", ":99999", ":-1", ":\u0663", ":\uff10", ": 80", ":80:80", ":000080")
        for b in bad:
            h = "http://www.ridepatco.org%s/schedules/TW_2026-12-28.pdf" % b
            self.assertIsNone(P.resolve_href(PAGE_URL, h), b)
            self.assertFalse(P.port_ok(h), b)
            g = F.get_upgraded(h, get=lambda *a, **k: self.fail("no request for %r" % b))
            self.assertIsNone(g["status"], b)
            self.assertIn("unusable URL", g["error"], b)
            with self.assertRaises(F.FetchError):
                F._check_host(h)
        for ok in (":80", ":443", ":65535", ":1", ""):
            h = "https://www.ridepatco.org%s/schedules/TW_2026-12-28.pdf" % ok
            self.assertTrue(P.port_ok(h), ok)
            self.assertIsNotNone(P.resolve_href(PAGE_URL, h), ok)
        self.assertTrue(P.port_ok("http://[::1]:8080/x.pdf"))
        self.assertFalse(P.port_ok("http://[::1]:0/x.pdf"))

    # ---------------------------------------------------------------- 7. statuses
    def test_retired_statuses_are_gone(self):
        def read(p):
            with open(p, encoding="utf-8") as fh:
                return fh.read()
        for mod in (P, F):
            self.assertNotIn('"withdrawal_unconfirmed"', read(mod.__file__))
        src = read(os.path.join(os.path.dirname(P.__file__), "patco_hourly.py"))
        self.assertNotIn('"withdrawal_unconfirmed"', src)
        self.assertNotIn('"special_section_changed"', src)
        r1 = self.base()
        seen = set()
        for items in (["<LI>None at this time."], [li(self.U27, self.T27)], [li(self.U27, self.T27), self.news(self.U31)]):
            seen.add(run(items, self.files(), prev=r1["state"], now=NOW + dt.timedelta(hours=1))["page_status"])
        self.assertEqual(seen, {"ok", "ok_empty"})

    def test_handoff_shape_carried_entry(self):
        r1 = self.base()
        r2 = run([li(self.U27, self.T27)], self.files(), prev=r1["state"], now=NOW + dt.timedelta(hours=1))
        keys = {p["url"]: set(p) for p in r2["publish"]}
        self.assertEqual(keys[self.U31] - keys[self.U27], {"carried"})
        self.assertNotIn("carried", keys[self.U27])



class CarryEdgeCaseTests(unittest.TestCase):
    """Edge cases of carrying: a cut before the first item, a tracked file listed without a link, specials whose link
    text says "timetable", carrying through yesterday, the horizon of the previous run, known_timetables, a suppressed
    timetable and the suppress feedback, cancelled-special text, a suppress file with a BOM, a horizon of 0 or less."""
    U27, U31, U01 = S + "TW_2026-12-27.pdf", S + "2026-12-31_NYE.pdf", S + "2027-01-01_NewYearsDay.pdf"
    T27, T31, T01 = "Sunday, December 27, 2026", "Thursday, December 31, 2026", "Friday, January 1, 2027"

    def files(self):
        return {self.U27: pdf("7" * 64, "SUNDAY, 12/27"), self.U31: pdf("1" * 64, "THURSDAY, 12/31"),
                self.U01: pdf("0" * 64, "FRIDAY, 1/1")}

    def base(self):
        return run([li(self.U27, self.T27), li(self.U31, self.T31)], self.files())

    @staticmethod
    def carried(r):
        return [(p["url"], p["carried"]["reason"]) for p in r["publish"] if p.get("carried")]

    def test_cut_before_the_first_item_is_part_of_the_heading(self):
        r1 = self.base()
        for cut in (b"<HR>", b"<H3>Holiday and track work schedules</H3>", b"<P><B>HOLIDAY SCHEDULES:</B></P>",
                    b"<P><B>Looking for a schedule?</B></P>"):
            h = page([li(self.U27, self.T27), li(self.U31, self.T31), li(self.U01, self.T01)]).replace(
                b"<UL>", cut + b"<UL>", 1)
            r = P.discover(h, PAGE_URL, NOW + dt.timedelta(hours=1), self.files(), r1["state"], CFG)
            self.assertEqual((r["page_status"], r["authoritative"]), ("ok", True), cut)
            self.assertEqual(sorted(p["url"] for p in r["publish"]), sorted([self.U27, self.U31, self.U01]), cut)
            self.assertEqual(self.carried(r), [], cut)
            self.assertEqual(issues(r), [], cut)
            self.assertIn(("new", self.U01), [(c["change"], c["url"]) for c in r["changes"]], cut)
            self.assertEqual([n["key"] for n in infos(r, "section_layout_cut_skipped")], ["cut:0"], cut)
        # the same cut AFTER the first item still ends the section (the file after it is carried outside_section)
        r = run([li(self.U27, self.T27), "<hr>", li(self.U31, self.T31)], self.files(), prev=r1["state"],
                now=NOW + dt.timedelta(hours=1))
        self.assertEqual(self.carried(r), [(self.U31, "outside_section")])
        self.assertEqual([n["key"] for n in issues(r)], ["page:section_changed"])

    def test_outside_message_on_a_page_that_is_not_understood(self):
        # a page that is not understood (its end did not arrive): the outside: issue must not claim "not published"
        # (nothing is withdrawn on such a run, so a file that was in the feed stays in it)
        h = page([li(self.U27, self.T27), "<hr>" + li(self.U01, self.T01)])
        h = h[:h.lower().rfind(b"</html>")]
        r = P.discover(h, PAGE_URL, NOW, self.files(), None, dict(CFG, require_html_end=True))
        self.assertEqual((r["page_status"], r["authoritative"]), ("truncated", False))
        msg = [n["message"] for n in r["notifications"] if n["key"] == "outside:" + self.U01]
        self.assertTrue(msg and "not newly published" in msg[0] and "left exactly as it was" in msg[0], msg)

    def test_tracked_file_listed_without_a_link_is_carried(self):
        r1 = self.base()
        nl = "<LI>Thursday, December 31, 2026 (schedule coming soon)"
        r2 = run([li(self.U27, self.T27), nl, li(self.U01, self.T01)], self.files(), prev=r1["state"],
                 now=NOW + dt.timedelta(hours=1))
        self.assertEqual((r2["page_status"], r2["authoritative"]), ("ok", True))
        self.assertEqual(self.carried(r2), [(self.U31, "listed_without_link")])
        self.assertIn(("new", self.U01), [(c["change"], c["url"]) for c in r2["changes"]])   # new special at once
        iss = [n for n in issues(r2) if n["key"].startswith("nolink:")]
        self.assertEqual(len(iss), 1)
        self.assertIn("STILL PUBLISHED", iss[0]["message"])
        self.assertIn("suppress_urls.json", iss[0]["message"])
        self.assertEqual(iss[0].get("urls"), [self.U31])
        self.assertEqual(r2["state"]["listed_nolink_runs"], {self.U31: 1})
        r3 = run([li(self.U27, self.T27), nl, li(self.U01, self.T01)], self.files(), prev=r2["state"],
                 now=NOW + dt.timedelta(hours=2))
        self.assertEqual(r3["state"]["listed_nolink_runs"], {self.U31: 2})
        r4 = run([li(self.U27, self.T27), li(self.U31, self.T31), li(self.U01, self.T01)], self.files(),
                 prev=r3["state"], now=NOW + dt.timedelta(hours=3))
        self.assertEqual((self.carried(r4), issues(r4)), ([], []))
        self.assertNotIn("listed_nolink_runs", r4["state"])
        # nothing linked at all, the line's date is tracked: understood (ok_unlinked_only): 12/31
        # carried (listed_without_link), 12/27 (no longer listed) waits for its withdrawal
        r5 = run([nl], self.files(), prev=r1["state"], now=NOW + dt.timedelta(hours=1))
        self.assertEqual((r5["page_status"], r5["authoritative"]), ("ok_unlinked_only", True))
        self.assertEqual(sorted(self.carried(r5)),
                         sorted([(self.U27, "withdrawal_pending"), (self.U31, "listed_without_link")]))
        # ... but with an undated note next to it, or for an untracked date: not understood
        r6 = run([nl, "<LI>Trains will operate on a modified schedule. Check back later."], self.files(),
                 prev=r1["state"], now=NOW + dt.timedelta(hours=1))
        self.assertEqual((r6["page_status"], r6["authoritative"]), ("dated_items_without_links", False))
        r7 = run(["<LI>Friday, January 1, 2027 (schedule coming soon)"], self.files(), prev=r1["state"],
                 now=NOW + dt.timedelta(hours=1))
        self.assertEqual((r7["page_status"], r7["authoritative"]), ("dated_items_without_links", False))

    def test_cancelled_special_text_withdraws_it(self):
        for t in ("trackwork cancelled, regular schedule in effect", "regular schedules are in effect",
                  "Regular Schedule in effect", "track work canceled", "None at this time"):
            self.assertTrue(P.EMPTY_RX.search(t), t)
        r1 = self.base()
        cx = "<LI>Sunday, December 27, 2026 - trackwork cancelled, regular schedule in effect"
        r2 = run([cx, li(self.U31, self.T31)], self.files(), prev=r1["state"], now=NOW + dt.timedelta(hours=1))
        self.assertEqual((r2["page_status"], r2["authoritative"]), ("ok", True))
        self.assertEqual(self.carried(r2), [(self.U27, "withdrawal_pending")])
        self.assertEqual([n["key"] for n in issues(r2)], ["wd:" + self.U27])
        self.assertEqual(len(infos(r2, "dated_item_no_special")), 1)
        r3 = run([cx, li(self.U31, self.T31)], self.files(), prev=r2["state"], now=NOW + dt.timedelta(hours=2))
        self.assertIn(("withdrawn", self.U27), [(c["change"], c["url"]) for c in r3["changes"]])
        self.assertNotIn(self.U27, [p["url"] for p in r3["publish"]])
        # the cancelled line alone: an understood, empty page (no freeze)
        r4 = run([cx], self.files(), prev=r1["state"], now=NOW + dt.timedelta(hours=1))
        self.assertEqual((r4["page_status"], r4["authoritative"]), ("ok_empty", True))

    def test_specials_whose_link_text_says_timetable(self):
        r1 = self.base()
        news = '<hr><P><B>News</B><BR>View the <A HREF="%s">New Year\'s Eve timetable</A>.</P>' % self.U31
        # listed in the section and linked as a "timetable" elsewhere: still the special
        r2 = run([li(self.U27, self.T27), li(self.U31, self.T31), news], self.files(), prev=r1["state"],
                 now=NOW + dt.timedelta(hours=1))
        self.assertEqual(sorted(p["url"] for p in r2["publish"]), sorted([self.U27, self.U31]))
        self.assertEqual([i["status"] for i in r2["items"] if i["url"] == self.U31], ["ok"])
        self.assertEqual(issues(r2), [])
        self.assertNotIn(self.U31, P.timetable_urls(P.scan_page(page([li(self.U27, self.T27), li(self.U31, self.T31),
                                                                        news]), PAGE_URL), PAGE_URL, r1["state"]))
        # moved into that news note: carried outside_section (not dropped, no base: issue)
        r3 = run([li(self.U27, self.T27), news], self.files(), prev=r1["state"], now=NOW + dt.timedelta(hours=1))
        self.assertEqual(self.carried(r3), [(self.U31, "outside_section")])
        self.assertEqual([n["key"] for n in issues(r3)], ["page:section_changed"])
        # a link whose FILE NAME says timetable is the regular timetable whatever the state says
        self.assertIn(TT_OLD_ABS, P.timetable_urls(P.scan_page(page([li(self.U27, self.T27)]), PAGE_URL), PAGE_URL,
                                                   r1["state"]))

    def test_known_timetables_do_not_poison_tracking(self):
        r1 = self.base()
        banner = '<P><A HREF="%s">PATCO Timetable for New Year\'s Eve</A></P>' % self.U31
        r2 = run([li(self.U27, self.T27), li(self.U31, self.T31), banner], self.files(), prev=r1["state"],
                 now=NOW + dt.timedelta(hours=1))
        r3 = run([li(self.U27, self.T27), li(self.U31, self.T31)], self.files(), prev=r2["state"],
                 now=NOW + dt.timedelta(hours=2))
        r4 = run([li(self.U27, self.T27)], self.files(), prev=r3["state"], now=NOW + dt.timedelta(hours=3))
        self.assertEqual(self.carried(r4), [(self.U31, "withdrawal_pending")])
        self.assertEqual([n["key"] for n in issues(r4)], ["wd:" + self.U31])

    def test_outside_carry_through_yesterday_only(self):
        r1 = self.base()
        news = '<hr><P><B>News</B><BR>The <A HREF="%s">schedule</A> has changed.</P>' % self.U27
        r2 = run([li(self.U31, self.T31), news], self.files(), prev=r1["state"],
                 now=at("2026-12-27T22:00:00-05:00"))
        self.assertEqual(self.carried(r2), [(self.U27, "outside_section")])
        r3 = run([li(self.U31, self.T31), news], self.files(), prev=r2["state"],
                 now=at("2026-12-28T00:30:00-05:00"))          # 12/27 is yesterday: its after-midnight trains
        self.assertEqual(self.carried(r3), [(self.U27, "outside_section")])
        r4 = run([li(self.U31, self.T31), news], self.files(), prev=r3["state"],
                 now=at("2026-12-29T00:30:00-05:00"))
        self.assertEqual((self.carried(r4), issues(r4)), ([], []))
        # gone entirely: not carried for yesterday (withdrawal_pending ends at the date, as before)
        r5 = run([li(self.U31, self.T31)], self.files(), prev=r2["state"], now=at("2026-12-28T00:30:00-05:00"))
        self.assertEqual(self.carried(r5), [])

    def test_horizon_is_the_previous_runs(self):
        far = S + "TW_2027-01-03.pdf"          # 12/26 + 8 days: beyond the 7-day horizon of the 12/26 run
        f = dict(self.files(), **{far: pdf("3" * 64, "SUNDAY, 1/3")})
        r1 = run([li(self.U27, self.T27), li(far, "Sunday, January 3, 2027")], f)
        nxt = NOW.astimezone(P.TZ).date() + dt.timedelta(days=1)
        self.assertNotIn(far, P.tracked_items(r1["state"], nxt))            # was: tracked from 12/27 (12/27 + 7)
        r2 = run([li(self.U27, self.T27)], f, prev=r1["state"], now=at("2026-12-27T00:30:00-05:00"))
        self.assertEqual((self.carried(r2), issues(r2)), ([], []))
        self.assertIn("beyond the 7-day horizon", {n["key"]: n["message"] for n in infos(r2, "withdrawn")}["wd:" + far])
        # the wd: message does not claim trip updates the feed may not have had
        r3 = run([li(self.U27, self.T27)], self.files(), prev=self.base()["state"], now=NOW + dt.timedelta(hours=1))
        msg = [n["message"] for n in issues(r3) if n["key"] == "wd:" + self.U31][0]
        self.assertIn("the same trip updates if the feed had them", msg)

    def test_suppressed_timetable_not_fetched_and_entry_feedback(self):
        h = page([li(self.U27, self.T27)])
        urls, tt = P.candidate_urls(h, PAGE_URL, None, NOW.astimezone(P.TZ).date(), 7, [TT_OLD_ABS])
        self.assertEqual(tt, [])
        urls, tt = P.candidate_urls(h, PAGE_URL, None, NOW.astimezone(P.TZ).date(), 7, [])
        self.assertEqual(tt, [TT_OLD_ABS])
        r1 = self.base()
        cases = {"schedules/2026-12-31_NYE.pdf": "suppress_entry_invalid",
                 S.upper()[:8] + S[8:] + "2026-12-31_nye.pdf": "suppress_entry_unmatched",
                 S + "OLD.pdf": "suppress_entry_unmatched"}
        for e, code in cases.items():
            r = run([li(self.U27, self.T27), li(self.U31, self.T31)], self.files(), prev=r1["state"],
                    now=NOW + dt.timedelta(hours=1), cfg={"suppress_urls": [e]})
            got = [(n["code"], n["severity"]) for n in r["notifications"] if n["code"].startswith("suppress_entry")]
            sev = "info" if e.endswith("OLD.pdf") else "issue"        # case-only difference / not a URL: issue
            self.assertEqual(got, [(code, sev)], e)
            self.assertIn(self.U31, [p["url"] for p in r["publish"]], e)   # nothing suppressed
        # a URL written without its scheme matches (norm_url) and suppresses, with no feedback note
        r = run([li(self.U27, self.T27), li(self.U31, self.T31)], self.files(), prev=r1["state"],
                now=NOW + dt.timedelta(hours=1), cfg={"suppress_urls": ["www.ridepatco.org/schedules/2026-12-31_NYE.pdf"]})
        self.assertNotIn(self.U31, [p["url"] for p in r["publish"]])
        self.assertEqual([n for n in r["notifications"] if n["code"].startswith("suppress_entry")], [])
        # an unmatched entry while a file is carried: issue (it may have been meant for the carried file)
        r = run([li(self.U27, self.T27)], self.files(), prev=r1["state"], now=NOW + dt.timedelta(hours=1),
                cfg={"suppress_urls": [S + "OLD.pdf"]})
        self.assertEqual([(n["code"], n["severity"]) for n in r["notifications"]
                          if n["code"].startswith("suppress_entry")], [("suppress_entry_unmatched", "issue")])

    def test_suppress_file_bom_and_horizon(self):
        with tempfile.TemporaryDirectory() as d:
            fp = os.path.join(d, "s.json")
            with open(fp, "wb") as fh:
                fh.write(b'\xef\xbb\xbf["' + self.U27.encode() + b'"]')
            self.assertEqual(F.load_suppress_file(fp), [self.U27])
            with open(fp, "wb") as fh:
                fh.write(b'["' + self.U27.encode() + b'",]')
            with self.assertRaises(ValueError):
                F.load_suppress_file(fp)
        import argparse
        self.assertEqual(F.nonneg_int("0"), 0)
        for bad in ("-1", "x"):
            with self.assertRaises(argparse.ArgumentTypeError):
                F.nonneg_int(bad)
        r1 = self.base()
        today = NOW.astimezone(P.TZ).date()
        self.assertEqual(sorted(P.tracked_items(r1["state"], today, horizon_days=0)), [])   # 12/27 is tomorrow


class UnlinkedLinesAndEmptyListTests(unittest.TestCase):
    """A single item whose link is replaced by dated text; an emptied list, or a page that is not understood, while
    specials are published; a special whose FILE NAME says timetable; the horizon of the run that built the hand-off;
    a line left with only its advisory link; "postponed"; lone surrogates in suppress entries."""
    U27, U31, U02, U03 = (S + "TW_2026-12-27.pdf", S + "2026-12-31_NYE.pdf", S + "TW_2027-01-02.pdf",
                          S + "TW_2027-01-03.pdf")
    T27, T31 = "Sunday, December 27, 2026", "Thursday, December 31, 2026"
    ADV = "https://www.ridepatco.org/news/Service-Advisory.html"

    def files(self):
        return {self.U27: pdf("7" * 64, "SUNDAY, 12/27"), self.U31: pdf("1" * 64, "THURSDAY, 12/31"),
                self.U02: pdf("2" * 64, "SATURDAY, 1/2"), self.U03: pdf("3" * 64, "SUNDAY, 1/3"),
                self.ADV: {"status": 200, "kind": "html", "sha256": "a" * 64}}

    carried = staticmethod(CarryEdgeCaseTests.carried)

    @staticmethod
    def keys(r, prefix):
        return [n["key"] for n in issues(r) if n["key"].startswith(prefix)]

    def test_single_item_unlinked_is_understood_and_suppress_works(self):
        h1 = 1
        r1 = run([li(self.U27, self.T27)], self.files())
        line = ["<LI>Sunday, December 27, 2026"]
        r2 = run(line, self.files(), prev=r1["state"], now=NOW + dt.timedelta(hours=h1))
        self.assertEqual((r2["page_status"], r2["authoritative"]), ("ok_unlinked_only", True))
        self.assertEqual(self.carried(r2), [(self.U27, "listed_without_link")])
        msg = [n["message"] for n in issues(r2, "dated_item_without_link")]
        self.assertTrue(msg and "STILL PUBLISHED" in msg[0] and "suppress" in msg[0], msg)
        sup = {"suppress_urls": [self.U27]}
        r3 = run(line, self.files(), prev=r2["state"], now=NOW + dt.timedelta(hours=2), cfg=sup)
        self.assertEqual((r3["page_status"], r3["authoritative"], r3["publish"]), ("ok_unlinked_only", True, []))
        self.assertIn(("suppressed", self.U27), [(c["change"], c["url"]) for c in r3["changes"]])
        self.assertEqual(r3["state"]["owner_suppressed"], {self.U27: "2026-12-27"})
        self.assertEqual(self.keys(r3, "nolink:"), [])                 # the owner acted: info only
        self.assertTrue(infos(r3, "dated_item_without_link"))
        # the next runs, also on the date itself: still understood (state owner_suppressed), nothing published, the
        # suppress entry counts as in use (no supnone: note)
        for h in (3, 22):
            r4 = run(line, self.files(), prev=r3["state"], now=NOW + dt.timedelta(hours=h), cfg=sup)
            self.assertEqual((r4["page_status"], r4["authoritative"], r4["publish"], issues(r4)),
                             ("ok_unlinked_only", True, [], []), h)
            self.assertFalse([n for n in r4["notifications"] if n["key"].startswith("supnone:")])
            r3 = r4
        # an unlinked line for a date with nothing published before, nothing else listed: not understood; the
        # feed's specials stay; page:not_authoritative at once (the page arrived whole) and the way out is named
        r5 = run(["<LI>Thursday, December 31, 2026"], self.files(), prev=r1["state"], now=NOW + dt.timedelta(hours=1))
        self.assertEqual((r5["page_status"], r5["authoritative"]), ("dated_items_without_links", False))
        self.assertEqual(self.keys(r5, "page:"), ["page:not_authoritative"])
        m5 = [n["message"] for n in issues(r5, "dated_item_without_link")][0]
        self.assertIn("suppress file", m5)
        self.assertIn("first run that understands the page", m5)
        # ... and so is a tracked date's unlinked line next to an undated note
        r6 = run(line + ["<LI>Trains will operate on a modified schedule. Check back later."], self.files(),
                 prev=r1["state"], now=NOW + dt.timedelta(hours=1))
        self.assertEqual((r6["page_status"], r6["authoritative"]), ("dated_items_without_links", False))

    def test_emptied_list_reads_like_none_and_frozen_pages_are_reported_at_once(self):
        r1 = run([li(self.U27, self.T27), li(self.U31, self.T31)], self.files())
        for items in ([], ["<LI>"], ["<LI></LI>"]):
            r2 = run(items, self.files(), prev=r1["state"], now=NOW + dt.timedelta(hours=1))
            self.assertEqual((r2["page_status"], r2["authoritative"]), ("ok_empty", True), items)
            self.assertTrue(r2["sections"][0].get("empty_list"), items)
            self.assertEqual(sorted(self.carried(r2)), sorted([(self.U27, "withdrawal_pending"),
                                                                (self.U31, "withdrawal_pending")]))
        r3 = run([], self.files(), prev=r2["state"], now=NOW + dt.timedelta(hours=2))
        self.assertEqual(sorted((c["change"], c["url"]) for c in r3["changes"]),
                         [("withdrawn", self.U31), ("withdrawn", self.U27)])
        # a page whose special section is found but not understood (here: only a pointer) while specials published
        # before are still in the feed: page:not_authoritative on the FIRST run, naming them
        rp = run(['<LI><A HREF="https://www.ridepatco.org/news/x.html">See the news page</A>'], self.files(),
                 prev=r1["state"], now=NOW + dt.timedelta(hours=1))
        self.assertEqual((rp["page_status"], rp["authoritative"]), ("pointer_only", False))
        mp = [n["message"] for n in issues(rp) if n["key"] == "page:not_authoritative"]
        self.assertTrue(mp and "TW_2026-12-27.pdf" in mp[0] and "suppress" in mp[0], mp)
        # without the special heading: the 3-run rule as before
        rn = run(["<LI>whatever"], self.files(), prev=r1["state"], now=NOW + dt.timedelta(hours=1),
                 heading="Service Information")
        self.assertEqual((rn["page_status"], self.keys(rn, "page:")), ("no_special_heading", []))

    def test_special_named_timetable_stays_a_special(self):
        u = S + "TimetableLCDs_Sunday_2026-12-27.pdf"
        f = dict(self.files(), **{u: pdf("9" * 64, "SUNDAY, 12/27")})
        r1 = run([li(u, self.T27)], f)
        self.assertEqual([p["url"] for p in r1["publish"]], [u])
        news = b'<tr><td><P><B>News</B><BR>The <A HREF="%s">Sunday timetable</A> is posted.</P></td></tr>' % u.encode()
        h = page([li(u, self.T27)]).replace(b"<tr><td><P><B>Need assistance?", news + b"<tr><td><P><B>Need assistance?")
        self.assertEqual(P.timetable_urls(P.scan_page(h, PAGE_URL), PAGE_URL, r1["state"]), [TT_OLD_ABS])
        self.assertEqual(P.timetable_named_specials(P.scan_page(h, PAGE_URL), PAGE_URL, r1["state"]),
                         {u: ["handed_off", "listed_dated"]})
        r2 = P.discover(h, PAGE_URL, NOW + dt.timedelta(hours=1), f, r1["state"], CFG)
        self.assertEqual([p["url"] for p in r2["publish"]], [u])
        self.assertEqual(self.keys(r2, "ttname:"), ["ttname:" + u])
        # first sight with the news link too: the line states the file name's date -> a special
        r2b = P.discover(h, PAGE_URL, NOW, f, None, CFG)
        self.assertEqual([p["url"] for p in r2b["publish"]], [u])
        # the regular timetable on a dated line stays the timetable (a line for another date, or one announcing the
        # regular schedule)
        for txt in ("Monday, December 28, 2026", "Thursday, December 31, 2026: Normal weekday schedule"):
            r = run([li(TT_OLD, txt)])
            self.assertEqual(r["items"][0]["status"], "skip_regular_timetable", txt)
            self.assertEqual(self.keys(r, "ttname:"), [], txt)
        # a special handed off last run that is still listed but no longer publishable: change entry 'unpublished'
        r3 = run([li(u, self.T27)], f, prev=r1["state"], now=NOW + dt.timedelta(hours=1),
                 cfg={"regular_page_text_sha": ["9" * 64 + "-p1"]})
        self.assertEqual(r3["items"][0]["status"], "skip_regular_timetable")
        self.assertIn(("unpublished", u, "skip_regular_timetable"),
                      [(c["change"], c["url"], c.get("status")) for c in r3["changes"]])

    def test_horizon_of_the_run_that_built_the_hand_off(self):
        items = [li(self.U27, self.T27), li(self.U02, "Saturday, January 2, 2027"),
                 li(self.U03, "Sunday, January 3, 2027")]
        r1 = run(items, self.files())
        self.assertEqual(r1["state"]["handoff_fetched_at"], NOW.astimezone(P.TZ).isoformat())
        later = NOW + dt.timedelta(days=2)
        cut = page(items)
        cut = cut[:cut.lower().rfind(b"</html>")]
        r2 = P.discover(cut, PAGE_URL, later, self.files(), r1["state"], dict(CFG, require_html_end=True))
        self.assertEqual(r2["page_status"], "truncated")
        self.assertEqual(r2["state"]["handoff_fetched_at"], r1["state"]["handoff_fetched_at"])
        self.assertNotEqual(r2["state"]["fetched_at"], r1["state"]["fetched_at"])
        tr = P.tracked_items(r2["state"], later.astimezone(P.TZ).date())
        self.assertIn(self.U02, tr)            # 1/2 = 12/26 + 7: in the feed
        self.assertNotIn(self.U03, tr)         # 1/3 was beyond the horizon of 12/26 (never in the feed)
        legacy = dict(r2["state"])
        legacy.pop("handoff_fetched_at")       # a state written by older code: fetched_at as before
        self.assertIn(self.U03, P.tracked_items(legacy, later.astimezone(P.TZ).date()))

    def test_line_left_with_only_its_advisory_link(self):
        adv = ' | <B>Service Advisory:</B> <A HREF="%s">Delays</A>' % self.ADV
        r1 = run([li(self.U27, self.T27, adv)], self.files())
        self.assertEqual([a["url"] for a in r1["publish"][0]["advisory"]], [self.ADV])
        r2 = run(["<LI>%s%s" % (self.T27, adv)], self.files(), prev=r1["state"], now=NOW + dt.timedelta(hours=1))
        self.assertEqual((r2["page_status"], r2["authoritative"]), ("ok_unlinked_only", True))
        self.assertEqual([p["url"] for p in r2["publish"]], [self.U27])
        self.assertEqual(self.carried(r2), [(self.U27, "listed_without_link")])
        self.assertEqual([c for c in r2["changes"] if c["change"] in ("new", "replaced")], [])
        m = [n["message"] for n in issues(r2, "dated_item_without_link")]
        self.assertTrue(m and "advisory link" in m[0], m)
        # an html link that is not the tracked file's advisory is still a news-only item (as before)
        other = "https://www.ridepatco.org/news/Other.html"
        r3 = run([li(other, self.T27)], dict(self.files(), **{other: {"status": 200, "kind": "html"}}),
                 prev=r1["state"], now=NOW + dt.timedelta(hours=1))
        self.assertEqual([p["url"] for p in r3["publish"]], [other])

    def test_postponed_withdraws(self):
        self.assertTrue(P.EMPTY_RX.search("Sunday, December 27, 2026 - postponed"))
        self.assertFalse(P.EMPTY_RX.search("Track work postponed from Saturday, December 26, 2026"))
        r1 = run([li(self.U27, self.T27), li(self.U31, self.T31)], self.files())
        items = ["<LI>Sunday, December 27, 2026 - postponed", li(self.U31, self.T31)]
        r2 = run(items, self.files(), prev=r1["state"], now=NOW + dt.timedelta(hours=1))
        self.assertEqual(self.carried(r2), [(self.U27, "withdrawal_pending")])
        r3 = run(items, self.files(), prev=r2["state"], now=NOW + dt.timedelta(hours=2))
        self.assertIn(("withdrawn", self.U27), [(c["change"], c["url"]) for c in r3["changes"]])
        # the single-item page too (was: dated_items_without_links, frozen)
        r4 = run(["<LI>Sunday, December 27, 2026 - postponed"], self.files(), prev=r1["state"],
                 now=NOW + dt.timedelta(hours=1))
        self.assertEqual((r4["page_status"], r4["authoritative"]), ("ok_empty", True))

    def test_lone_surrogates_in_suppress_entries(self):
        for bad in (["\ud800"], ["\udc80TW_2026-12-27.pdf"], [S + "TW_2026-12-27.pdf\ud800"], "x", [1]):
            with self.assertRaises(ValueError):
                F.valid_suppress_list(bad)
        self.assertEqual(F.valid_suppress_list([" b ", "a", "a", ""]), ["a", "b"])
        r1 = run([li(self.U27, self.T27)], self.files())
        r = run([li(self.U27, self.T27)], self.files(), prev=r1["state"], now=NOW + dt.timedelta(hours=1),
                cfg={"suppress_urls": ["\udc80TW_2026-12-27.pdf", S + "\ud800.pdf"]})
        json.dumps(r)
        self.assertEqual([p["url"] for p in r["publish"]], [self.U27])
        self.assertEqual(len([n for n in issues(r) if n["key"].startswith("supbad:")]), 1)

class CancelledAndNoSpecialWordingTests(unittest.TestCase):
    """A special still linked elsewhere is withdrawn only when every special section says just "None at this time."
    (or was emptied); a dated "cancelled" line or other no-special wording keeps it carried with a nospecial: issue
    (also after layout cuts); the wd: issue closes when the file is listed again but suppressed (also in another URL
    form); a linked line that says CANCELLED; the wording for yesterday's carried entry."""
    U27, U31 = S + "TW_2026-12-27.pdf", S + "2026-12-31_NYE.pdf"
    T27, T31 = "Sunday, December 27, 2026", "Thursday, December 31, 2026"
    files = CarryTrackedItemsTests.files
    U26 = CarryTrackedItemsTests.U26
    news = CarryTrackedItemsTests.news

    def base(self):
        return run([li(self.U27, self.T27), li(self.U31, self.T31)], self.files())

    def carried_of(self, r, u):
        return [p.get("carried") for p in r["publish"] if p["url"] == u]

    def test_cancelled_line_and_news_link_stays_carried_with_an_issue(self):
        r = self.base()
        items = [li(self.U27, self.T27), "<LI>%s - cancelled, regular schedule in effect" % self.T31,
                 self.news(self.U31)]
        for h in (1, 2, 3):
            r = run(items, self.files(), prev=r["state"], now=NOW + dt.timedelta(hours=h))
            self.assertEqual((r["page_status"], r["authoritative"]), ("ok", True))
            self.assertEqual(self.carried_of(r, self.U31), [{"reason": "outside_section", "missing_runs": h}])
            ns = [n for n in issues(r) if n["key"].startswith("nospecial:")]
            self.assertEqual(len(ns), 1)
            self.assertIn("STILL PUBLISHED", ns[0]["message"])
            self.assertIn("suppress", ns[0]["message"])
        # the owner suppresses it: dropped on the next run, the nospecial: line is info again
        r = run(items, self.files(), prev=r["state"], now=NOW + dt.timedelta(hours=4),
                cfg={"suppress_urls": [self.U31]})
        self.assertEqual([p["url"] for p in r["publish"]], [self.U27])
        self.assertEqual([n["key"] for n in issues(r) if n["key"].startswith("nospecial:")], [])

    def test_cancelled_line_without_a_link_elsewhere_is_withdrawn(self):
        r = self.base()
        items = [li(self.U27, self.T27), "<LI>%s - cancelled, regular schedule in effect" % self.T31]
        r = run(items, self.files(), prev=r["state"], now=NOW + dt.timedelta(hours=1))
        self.assertEqual(self.carried_of(r, self.U31), [{"reason": "withdrawal_pending", "missing_runs": 1}])
        r = run(items, self.files(), prev=r["state"], now=NOW + dt.timedelta(hours=2))
        self.assertEqual([p["url"] for p in r["publish"]], [self.U27])

    def test_none_at_this_time_and_news_link_stays_carried(self):
        # no wording of the section withdraws a file the page still links (a cut can follow any of it);
        # the one not linked anywhere is withdrawn as usual
        r = self.base()
        items = ["<LI>None at this time.", self.news(self.U31)]
        r = run(items, self.files(), prev=r["state"], now=NOW + dt.timedelta(hours=1))
        self.assertEqual((r["page_status"], r["authoritative"]), ("ok_empty", True))
        self.assertEqual(sorted((p["url"], p["carried"]["reason"]) for p in r["publish"]),
                         [(self.U31, "outside_section"), (self.U27, "withdrawal_pending")])
        self.assertIn("page:section_changed", [n["key"] for n in issues(r)])
        r = run(items, self.files(), prev=r["state"], now=NOW + dt.timedelta(hours=2))
        self.assertEqual([(p["url"], p["carried"]["reason"]) for p in r["publish"]], [(self.U31, "outside_section")])

    def test_cut_after_none_keeps_specials(self):
        # layouts: a label, sub-heading or <hr> right after "None", or an emptied list then an <hr> row,
        # with the real specials below: all carried, never withdrawn
        two = '<P><A HREF="%s">%s</A><BR><A HREF="%s">%s</A></P>' % (self.U27, self.T27, self.U31, self.T31)
        layouts = {
            "today_label": ["<LI><B>Today:</B> None at this time.", "<LI><B>Upcoming:</B>", li(self.U27, self.T27),
                            li(self.U31, self.T31)],
            "none_hr": ["<LI>None at this time.", "<hr>", two],
            "none_subheading": ["<LI>None at this time.", "<H3>Upcoming Special Schedules</H3>", two],
            "in_effect_bold": ["<LI>No special schedules in effect.", "<LI><B>UPCOMING:</B>", two],
            "emptied_list_hr_row": ["</UL></td></tr><tr><td><hr noshade size='1'></td></tr><tr><td>%s<UL>" % two],
        }
        for name, items in layouts.items():
            r = self.base()
            for h in (1, 2, 3):
                r = run(items, self.files(), prev=r["state"], now=NOW + dt.timedelta(hours=h))
            got = sorted((p["url"], (p.get("carried") or {}).get("reason")) for p in r["publish"])
            self.assertEqual(len(got), 2, (name, r["page_status"], got))
            self.assertTrue(all(reason in (None, "outside_section") for _, reason in got), (name, got))

    def test_yesterday_file_still_linked_is_carried(self):
        # 00:20 on 1/1, the section switches to "None at this time." while a news note links the NYE file
        r = run([li(self.U31, self.T31)], self.files(), now=at("2026-12-31T22:00:00-05:00"))
        r = run(["<LI>None at this time.", self.news(self.U31)], self.files(), prev=r["state"],
                now=at("2027-01-01T00:20:00-05:00"))
        self.assertEqual(self.carried_of(r, self.U31), [{"reason": "outside_section", "missing_runs": 1}])
        msg = [n["message"] for n in issues(r) if n["key"] == "page:section_changed"]
        self.assertIn("kept only for that service day's after-midnight trains", msg[0])

    def test_layout_cut_after_no_special_wording_keeps_specials(self):
        # an <hr> or bold label cut right after a line with EMPTY_RX wording; the specials follow outside
        # the section, still linked: carried outside_section, never withdrawn
        for first in ("<LI>%s - trackwork cancelled, regular schedule in effect" % self.T27,
                      "<LI>Regular schedules are in effect on weekdays.",
                      '<LI><A HREF="schedules.asp">Normal Schedule in Effect</A>'):
            for cut in ("<hr>", "<LI><B>WEEKEND TRACKWORK:</B>"):
                r = self.base()
                items = [first, cut, '<P><A HREF="%s">%s</A></P>' % (self.U31, self.T31)]
                for h in (1, 2, 3):
                    r = run(items, self.files(), prev=r["state"], now=NOW + dt.timedelta(hours=h))
                self.assertEqual(self.carried_of(r, self.U31), [{"reason": "outside_section", "missing_runs": 3}],
                                 (first, cut, r["page_status"], [(p["url"], p.get("carried")) for p in r["publish"]]))

    def test_control_moved_to_news_without_a_no_special_line_is_carried(self):
        r = self.base()
        r = run([li(self.U27, self.T27), self.news(self.U31)], self.files(), prev=r["state"],
                now=NOW + dt.timedelta(hours=1))
        self.assertEqual(self.carried_of(r, self.U31), [{"reason": "outside_section", "missing_runs": 1}])
        self.assertEqual([n["key"] for n in issues(r) if n["key"].startswith("nospecial:")], [])

    def test_one_of_two_sections_says_none_does_not_withdraw(self):
        # a second "Special Schedules" section saying "None at this time." says nothing about a file the first
        # section no longer lists: still carried outside_section (all 141 archived pages have one section)
        r = self.base()
        items = ["<LI>Trains will operate on a modified schedule; see the news below.",
                 "</UL></td></tr><tr><td><H2><B>Special Schedules</H2></B><UL><LI>None at this time.",
                 self.news(self.U31)]
        r = run(items, self.files(), prev=r["state"], now=NOW + dt.timedelta(hours=1))
        self.assertTrue(r["authoritative"])
        self.assertEqual(self.carried_of(r, self.U31), [{"reason": "outside_section", "missing_runs": 1}])

    def test_withdrawn_then_listed_while_suppressed_closes_the_issue(self):
        for relisted in (self.U31, self.U31.replace("https://", "http://")):
            r = self.base()
            for h in (1, 2, 3):
                r = run([li(self.U27, self.T27)], self.files(), prev=r["state"], now=NOW + dt.timedelta(hours=h))
            self.assertIn("wd:" + self.U31, [n["key"] for n in issues(r)])
            f = dict(self.files(), **{relisted: self.files()[self.U31]})
            r = run([li(self.U27, self.T27), li(relisted, self.T31)], f, prev=r["state"],
                    now=NOW + dt.timedelta(hours=4), cfg={"suppress_urls": [self.U31]})
            self.assertEqual([p["url"] for p in r["publish"]], [self.U27], relisted)
            self.assertNotIn("wd:" + self.U31, [n["key"] for n in issues(r)], relisted)
            self.assertEqual(r["state"]["withdrawn"], {}, relisted)

    def cxl(self, r):
        return [n["key"] for n in issues(r) if n["key"].startswith("cxl:")]

    def test_linked_line_that_says_cancelled(self):
        r = run([li(self.U27, self.T27), li(self.U31, self.T31, " - CANCELLED")], self.files())
        self.assertEqual([p["url"] for p in r["publish"]], [self.U27, self.U31])
        self.assertEqual(self.cxl(r), ["cxl:" + self.U31])
        r = run([li(self.U27, self.T27), li(self.U31, self.T31)], self.files())
        self.assertEqual(self.cxl(r), [])
        # inside the link text, and with an empty (icon) link text
        r = run([li(self.U27, self.T27), li(self.U31, self.T31 + " - CANCELLED")], self.files())
        self.assertEqual(self.cxl(r), ["cxl:" + self.U31])
        r = run([li(self.U27, self.T27), '<LI>%s - CANCELLED <A HREF="%s"><img src="pdf.gif"></A>' % (
            self.T31, self.U31)], self.files())
        self.assertEqual(self.cxl(r), ["cxl:" + self.U31])

    def test_rescheduled_wording_and_merged_lines(self):
        # a date AFTER the wording is part of the cancellation; a date BEFORE it is another (merged) line
        r = run([li(self.U27, self.T27), li(self.U31, self.T31, " - CANCELLED, rescheduled to Saturday, January 9, 2027")],
                self.files())
        self.assertEqual(self.cxl(r), ["cxl:" + self.U31])
        r = run([li(self.U27, self.T27), li(self.U31, self.T31, " - POSTPONED to Saturday, January 9, 2027")],
                self.files())
        self.assertEqual(self.cxl(r), ["cxl:" + self.U31])
        r = run([li(self.U27, self.T27), "<LI>Sunday, December 27, 2026 - trackwork cancelled, regular schedule in "
                 'effect <A HREF="%s">%s</A>' % (self.U31, self.T31)], self.files())
        self.assertEqual(self.cxl(r), [])

    def test_not_for_a_superseded_original(self):
        # the original marked cancelled next to its _Rev1: only the Rev1 is published, no cxl: for either
        rev = self.U31.replace(".pdf", "_Rev1.pdf")
        f = dict(self.files(), **{rev: pdf("5" * 64, "THURSDAY, 12/31")})
        r = run([li(self.U27, self.T27), li(self.U31, self.T31, " - CANCELLED, see the revised schedule"),
                 li(rev, self.T31 + " (revised)")], f)
        self.assertEqual([p["url"] for p in r["publish"]], [self.U27, rev])
        self.assertEqual(self.cxl(r), [])

    def test_yesterday_outside_wording(self):
        r = self.base()
        r = run([li(self.U27, self.T27), self.news(self.U31)], self.files(), prev=r["state"],
                now=at("2026-12-31T22:00:00-05:00"))
        u01 = S + "2027-01-01_NewYearsDay.pdf"
        f = dict(self.files(), **{u01: pdf("0" * 64, "FRIDAY, 1/1")})
        r = run([li(u01, "Friday, January 1, 2027"), self.news(self.U31)], f, prev=r["state"],
                now=at("2027-01-01T00:20:00-05:00"))
        self.assertEqual(self.carried_of(r, self.U31), [{"reason": "outside_section", "missing_runs": 2}])
        msg = [n["message"] for n in issues(r) if n["key"] == "page:section_changed"]
        self.assertEqual(len(msg), 1)
        self.assertIn("kept only for that service day's after-midnight trains", msg[0])


if __name__ == "__main__":
    unittest.main()
