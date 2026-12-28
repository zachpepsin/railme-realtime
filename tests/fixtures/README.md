# Test fixtures

Everything the tests in `tests/` read, and nothing else. Every file is a byte-exact copy (`.gitattributes` in this
folder turns off line-ending conversion: the saved schedules page has CRLF line ends). The tests never write here;
they write under `tests/_out/` or a temporary folder. 33 files, about 2.6 MB.

## From the web

Saved copies of public pages and PDFs. They are read as data only; nothing in them is executed.

| file | bytes | original URL | notes |
|---|---:|---|---|
| `web/schedules.asp.html` | 16,295 | https://www.ridepatco.org/schedules/schedules.asp | the live schedules page as served Fri, 25 Dec 2026 00:51:17 GMT (2026-12-24 19:51 New York); "the live page" of test_end_to_end, test_regressions_1, test_regressions_2 |
| `web/PATCO_Timetable_2025-12-01.pdf` | 377,779 | https://www.ridepatco.org/pdf/PATCO_Timetable_2025-12-01.pdf | Last-Modified Mon, 24 Nov 2025 19:22:01 GMT |
| `web/2026-12-24_ChristmasEve.pdf` | 186,187 | https://www.ridepatco.org/schedules/2026-12-24_ChristmasEve.pdf | Last-Modified Mon, 21 Dec 2026 16:58:56 GMT |
| `web/2026-12-25_ChristmasDay.pdf` | 372,334 | https://www.ridepatco.org/schedules/2026-12-25_ChristmasDay.pdf | Last-Modified Mon, 21 Dec 2026 16:58:57 GMT |
| `web/TW_2026-12-26.pdf` | 313,432 | https://www.ridepatco.org/schedules/TW_2026-12-26.pdf | Last-Modified Wed, 23 Dec 2026 15:03:44 GMT |
| `web/TW_2026-12-27.pdf` | 309,615 | https://www.ridepatco.org/schedules/TW_2026-12-27.pdf | Last-Modified Wed, 23 Dec 2026 15:03:47 GMT |
| `web/2026-12-02.pdf` | 196,400 | https://www.drpa.org/PATCOschedules/2026-12-02.pdf | the two-direction special schedule of 2026-12-02 (download time not recorded) |
| `web/schedules_asp_wayback.tar.gz` | 39,305 | Internet Archive captures of the schedules page, one URL per member (list below) | 141 raw captures (`id_` form, as archived, no Wayback toolbar), 2015-02-06 to 2026-12-06; members `schedules_asp_wayback/<capture time>.html` |

The five ridepatco.org PDFs are the bodies the fetch layer stored in the live run of 2026-12-26 (18:19 New York); their
sha256 values are the ones in `live_run_2026-12-26_file_index.json`, and `common.make_live_fetch_cache()` rebuilds
that run's fetch cache from them (it refuses a file whose sha256 differs).

Used by: the PDFs and the page by test_end_to_end (all of them), test_regressions_1 (the page, TW_2026-12-26.pdf) and
test_regressions_2 (the page and the five ridepatco.org PDFs through the fetch cache); the tarball by test_discovery
(every link ever listed on the page resolves the same way; skipped if the tarball is missing).

## Made by this project

| file | bytes | what it is | used by |
|---|---:|---|---|
| `patco_20251201_faresV2/` (17 files) | 314,567 | RailMe's static GTFS for PATCO, the folder the feed is built against (`prodCsvFolder`), copied from the RailMe data repo (github.com/zachpepsin/RailMe, `prod/patco/patco_20251201_faresV2`) | test_highlight_scope, test_regressions_2, test_end_to_end |
| `live_run_2026-12-26_file_index.json` | 13,225 | the fetch layer's `file_index.json` from the live run of 2026-12-26 (URL, status, ETag / Last-Modified and sha256 of each stored body) | test_regressions_2, test_end_to_end (via `common.make_live_fetch_cache`) |
| `expected_parses/*.json` (4 files) | 400,959 | what the PDF parser (`patco_pdf_parse_v3.py`, three readings that must agree) produced for 2026-12-02.pdf, 2026-12-25_ChristmasDay.pdf, TW_2026-12-26.pdf and TW_2026-12-27.pdf | test_end_to_end (cases A and G: the parse made inside patco_hourly.py must equal these) |
| `old_code/patco_special_diff_earlier.py` | 77,594 | a verbatim copy of `patco_special_diff.py` as it was before the owner-rule fixes; not used by the pipeline | test_owner_rule_edge_cases (checks 1g and 3d run it on the same inputs, to record what the old rule did) |

To refresh `expected_parses/` after a deliberate parser change: run `python -I tests/test_end_to_end.py`, then copy
the parse files that `tests/_out/end_to_end/A_live_run/out/run_summary.json` lists under `steps.parse.files[].parsed`
(and the one of `G_two_direction_reference` for 2026-12-02.pdf) over the files here, named after the PDF.

## Wayback captures in `web/schedules_asp_wayback.tar.gz`

Member, then the URL it was downloaded from (`https://web.archive.org/web/<capture time>id_/<URL as archived>`).

```
20150206031115.html  https://web.archive.org/web/20150206031115id_/http://www.ridepatco.org:80/schedules/schedules.asp
20150701182223.html  https://web.archive.org/web/20150701182223id_/http://www.ridepatco.org/schedules/schedules.asp
20150903042733.html  https://web.archive.org/web/20150903042733id_/http://www.ridepatco.org:80/schedules/schedules.asp
20151021073815.html  https://web.archive.org/web/20151021073815id_/http://www.ridepatco.org:80/schedules/schedules.asp
20151130094719.html  https://web.archive.org/web/20151130094719id_/http://www.ridepatco.org:80/schedules/schedules.asp
20151223114615.html  https://web.archive.org/web/20151223114615id_/http://www.ridepatco.org:80/schedules/schedules.asp
20160406210939.html  https://web.archive.org/web/20160406210939id_/http://www.ridepatco.org:80/schedules/schedules.asp
20160611015457.html  https://web.archive.org/web/20160611015457id_/http://www.ridepatco.org:80/schedules/schedules.asp
20160808191611.html  https://web.archive.org/web/20160808191611id_/http://www.ridepatco.org:80/schedules/schedules.asp
20161210063211.html  https://web.archive.org/web/20161210063211id_/http://www.ridepatco.org/schedules/schedules.asp
20170429193903.html  https://web.archive.org/web/20170429193903id_/http://www.ridepatco.org:80/schedules/schedules.asp
20171027181622.html  https://web.archive.org/web/20171027181622id_/http://www.ridepatco.org:80/schedules/schedules.asp
20171230071049.html  https://web.archive.org/web/20171230071049id_/http://www.ridepatco.org:80/schedules/schedules.asp
20180616142136.html  https://web.archive.org/web/20180616142136id_/http://www.ridepatco.org:80/schedules/schedules.asp
20181028161138.html  https://web.archive.org/web/20181028161138id_/http://www.ridepatco.org:80/schedules/schedules.asp
20181104224539.html  https://web.archive.org/web/20181104224539id_/http://www.ridepatco.org/schedules/schedules.asp
20181116161526.html  https://web.archive.org/web/20181116161526id_/http://www.ridepatco.org:80/schedules/schedules.asp
20181118174750.html  https://web.archive.org/web/20181118174750id_/http://www.ridepatco.org/schedules/schedules.asp
20181202192218.html  https://web.archive.org/web/20181202192218id_/http://www.ridepatco.org/schedules/schedules.asp
20181209195818.html  https://web.archive.org/web/20181209195818id_/http://www.ridepatco.org/schedules/schedules.asp
20181216174347.html  https://web.archive.org/web/20181216174347id_/http://www.ridepatco.org/schedules/schedules.asp
20181223194024.html  https://web.archive.org/web/20181223194024id_/http://www.ridepatco.org/schedules/schedules.asp
20181229194242.html  https://web.archive.org/web/20181229194242id_/http://www.ridepatco.org:80/schedules/schedules.asp
20190104141133.html  https://web.archive.org/web/20190104141133id_/http://www.ridepatco.org/schedules/schedules.asp
20190113191337.html  https://web.archive.org/web/20190113191337id_/http://www.ridepatco.org/schedules/schedules.asp
20190120161618.html  https://web.archive.org/web/20190120161618id_/http://www.ridepatco.org:80/schedules/schedules.asp
20190127191307.html  https://web.archive.org/web/20190127191307id_/http://www.ridepatco.org/schedules/schedules.asp
20190203181959.html  https://web.archive.org/web/20190203181959id_/http://www.ridepatco.org/schedules/schedules.asp
20190210193428.html  https://web.archive.org/web/20190210193428id_/http://www.ridepatco.org/schedules/schedules.asp
20190218164641.html  https://web.archive.org/web/20190218164641id_/http://ridepatco.org:80/schedules/schedules.asp
20190304102153.html  https://web.archive.org/web/20190304102153id_/http://www.ridepatco.org:80/schedules/schedules.asp
20190322064245.html  https://web.archive.org/web/20190322064245id_/http://ridepatco.org:80/schedules/schedules.asp
20190326122456.html  https://web.archive.org/web/20190326122456id_/http://www.ridepatco.org/schedules/schedules.asp
20190331204137.html  https://web.archive.org/web/20190331204137id_/http://www.ridepatco.org:80/schedules/schedules.asp
20190422141859.html  https://web.archive.org/web/20190422141859id_/http://ridepatco.org:80/schedules/schedules.asp
20190524070732.html  https://web.archive.org/web/20190524070732id_/http://ridepatco.org:80/schedules/schedules.asp
20190602062301.html  https://web.archive.org/web/20190602062301id_/http://www.ridepatco.org:80/schedules/schedules.asp
20190628182141.html  https://web.archive.org/web/20190628182141id_/http://www.ridepatco.org:80/schedules/schedules.asp
20190725222450.html  https://web.archive.org/web/20190725222450id_/http://ridepatco.org:80/schedules/schedules.asp
20190825000833.html  https://web.archive.org/web/20190825000833id_/http://www.ridepatco.org/schedules/schedules.asp
20190830042348.html  https://web.archive.org/web/20190830042348id_/http://www.ridepatco.org:80/schedules/schedules.asp
20190927151714.html  https://web.archive.org/web/20190927151714id_/http://ridepatco.org:80/schedules/schedules.asp
20191006063914.html  https://web.archive.org/web/20191006063914id_/http://www.ridepatco.org:80/schedules/schedules.asp
20191017122945.html  https://web.archive.org/web/20191017122945id_/http://www.ridepatco.org/schedules/schedules.asp
20191025225317.html  https://web.archive.org/web/20191025225317id_/http://ridepatco.org:80/schedules/schedules.asp
20191114145648.html  https://web.archive.org/web/20191114145648id_/http://ridepatco.org/schedules/schedules.asp
20191119054415.html  https://web.archive.org/web/20191119054415id_/http://www.ridepatco.org/schedules/schedules.asp
20191128225207.html  https://web.archive.org/web/20191128225207id_/http://www.ridepatco.org:80/schedules/schedules.asp
20191225102250.html  https://web.archive.org/web/20191225102250id_/http://ridepatco.org:80/schedules/schedules.asp
20200124144502.html  https://web.archive.org/web/20200124144502id_/http://ridepatco.org:80/schedules/schedules.asp
20200223204123.html  https://web.archive.org/web/20200223204123id_/http://ridepatco.org:80/schedules/schedules.asp
20200329045833.html  https://web.archive.org/web/20200329045833id_/http://www.ridepatco.org:80/schedules/schedules.asp
20200428174901.html  https://web.archive.org/web/20200428174901id_/http://www.ridepatco.org:80/schedules/schedules.asp
20200528193155.html  https://web.archive.org/web/20200528193155id_/http://www.ridepatco.org:80/schedules/schedules.asp
20200728020710.html  https://web.archive.org/web/20200728020710id_/http://www.ridepatco.org:80/schedules/schedules.asp
20200814191346.html  https://web.archive.org/web/20200814191346id_/http://www.ridepatco.org/schedules/schedules.asp
20200908123445.html  https://web.archive.org/web/20200908123445id_/http://www.ridepatco.org/schedules/schedules.asp
20200918210044.html  https://web.archive.org/web/20200918210044id_/http://ridepatco.org/schedules/schedules.asp
20201020022654.html  https://web.archive.org/web/20201020022654id_/http://www.ridepatco.org/schedules/schedules.asp
20201102161334.html  https://web.archive.org/web/20201102161334id_/http://www.ridepatco.org/schedules/schedules.asp
20201129081941.html  https://web.archive.org/web/20201129081941id_/http://ridepatco.org/schedules/schedules.asp
20210122071319.html  https://web.archive.org/web/20210122071319id_/http://ridepatco.org/schedules/schedules.asp
20210126060705.html  https://web.archive.org/web/20210126060705id_/http://www.ridepatco.org/schedules/schedules.asp
20210417033051.html  https://web.archive.org/web/20210417033051id_/http://ridepatco.org/schedules/schedules.asp
20210619113926.html  https://web.archive.org/web/20210619113926id_/http://www.ridepatco.org/schedules/schedules.asp
20210921132925.html  https://web.archive.org/web/20210921132925id_/http://www.ridepatco.org/schedules/schedules.asp
20211031024804.html  https://web.archive.org/web/20211031024804id_/http://www.ridepatco.org/schedules/schedules.asp
20211207173345.html  https://web.archive.org/web/20211207173345id_/http://www.ridepatco.org/schedules/schedules.asp
20220105014052.html  https://web.archive.org/web/20220105014052id_/http://www.ridepatco.org/schedules/schedules.asp
20220406221750.html  https://web.archive.org/web/20220406221750id_/http://www.ridepatco.org/schedules/schedules.asp
20220528125729.html  https://web.archive.org/web/20220528125729id_/http://www.ridepatco.org/schedules/schedules.asp
20220605120457.html  https://web.archive.org/web/20220605120457id_/http://ridepatco.org/schedules/schedules.asp
20220813192108.html  https://web.archive.org/web/20220813192108id_/http://ridepatco.org/schedules/schedules.asp
20221206184146.html  https://web.archive.org/web/20221206184146id_/http://ridepatco.org/schedules/schedules.asp
20221230044320.html  https://web.archive.org/web/20221230044320id_/http://www.ridepatco.org/schedules/schedules.asp
20230116224121.html  https://web.archive.org/web/20230116224121id_/http://www.ridepatco.org/schedules/schedules.asp
20230216184753.html  https://web.archive.org/web/20230216184753id_/http://www.ridepatco.org/schedules/schedules.asp
20230318003509.html  https://web.archive.org/web/20230318003509id_/http://ridepatco.org/schedules/schedules.asp
20230321200835.html  https://web.archive.org/web/20230321200835id_/http://ridepatco.org/schedules/schedules.asp
20230602175228.html  https://web.archive.org/web/20230602175228id_/http://www.ridepatco.org/schedules/schedules.asp
20230722194231.html  https://web.archive.org/web/20230722194231id_/http://www.ridepatco.org/schedules/schedules.asp
20231004041858.html  https://web.archive.org/web/20231004041858id_/http://ridepatco.org/schedules/schedules.asp
20240221161728.html  https://web.archive.org/web/20240221161728id_/http://ridepatco.org/schedules/schedules.asp
20240222064707.html  https://web.archive.org/web/20240222064707id_/http://www.ridepatco.org/schedules/schedules.asp
20240320230519.html  https://web.archive.org/web/20240320230519id_/http://www.ridepatco.org/schedules/schedules.asp
20240329164452.html  https://web.archive.org/web/20240329164452id_/http://www.ridepatco.org/schedules/schedules.asp
20240527172604.html  https://web.archive.org/web/20240527172604id_/http://www.ridepatco.org/schedules/schedules.asp
20240612205204.html  https://web.archive.org/web/20240612205204id_/http://ridepatco.org/schedules/schedules.asp
20240614210110.html  https://web.archive.org/web/20240614210110id_/http://ridepatco.org/schedules/schedules.asp
20240616040303.html  https://web.archive.org/web/20240616040303id_/http://ridepatco.org/schedules/schedules.asp
20240616215101.html  https://web.archive.org/web/20240616215101id_/http://ridepatco.org/schedules/schedules.asp
20240617222516.html  https://web.archive.org/web/20240617222516id_/http://www.ridepatco.org/schedules/schedules.asp
20240623101757.html  https://web.archive.org/web/20240623101757id_/http://ridepatco.org/schedules/schedules.asp
20240630132706.html  https://web.archive.org/web/20240630132706id_/http://ridepatco.org/schedules/schedules.asp
20240702114428.html  https://web.archive.org/web/20240702114428id_/http://ridepatco.org/schedules/schedules.asp
20240914001022.html  https://web.archive.org/web/20240914001022id_/http://www.ridepatco.org/schedules/schedules.asp
20240917162515.html  https://web.archive.org/web/20240917162515id_/http://ridepatco.org/schedules/schedules.asp
20241003223314.html  https://web.archive.org/web/20241003223314id_/http://www.ridepatco.org/schedules/schedules.asp
20241005103901.html  https://web.archive.org/web/20241005103901id_/http://ridepatco.org/schedules/schedules.asp
20241210031725.html  https://web.archive.org/web/20241210031725id_/http://ridepatco.org/schedules/schedules.asp
20241231043935.html  https://web.archive.org/web/20241231043935id_/http://www.ridepatco.org/schedules/schedules.asp
20250112152205.html  https://web.archive.org/web/20250112152205id_/http://www.ridepatco.org/schedules/schedules.asp
20250116082235.html  https://web.archive.org/web/20250116082235id_/http://www.ridepatco.org/schedules/schedules.asp
20250123093838.html  https://web.archive.org/web/20250123093838id_/http://www.ridepatco.org/schedules/schedules.asp
20250206154539.html  https://web.archive.org/web/20250206154539id_/https://www.ridepatco.org/schedules/schedules.asp
20250212074131.html  https://web.archive.org/web/20250212074131id_/https://ridepatco.org/schedules/schedules.asp
20250428062442.html  https://web.archive.org/web/20250428062442id_/https://ridepatco.org/schedules/schedules.asp
20250502013110.html  https://web.archive.org/web/20250502013110id_/https://ridepatco.org/schedules/schedules.asp
20250505071340.html  https://web.archive.org/web/20250505071340id_/https://www.ridepatco.org/schedules/schedules.asp
20250618051121.html  https://web.archive.org/web/20250618051121id_/https://www.ridepatco.org/schedules/schedules.asp
20250704025105.html  https://web.archive.org/web/20250704025105id_/https://ridepatco.org/schedules/schedules.asp
20250709022806.html  https://web.archive.org/web/20250709022806id_/https://www.ridepatco.org/schedules/schedules.asp
20250719180106.html  https://web.archive.org/web/20250719180106id_/https://ridepatco.org/schedules/schedules.asp
20250903185819.html  https://web.archive.org/web/20250903185819id_/https://ridepatco.org/schedules/schedules.asp
20251006072318.html  https://web.archive.org/web/20251006072318id_/https://www.ridepatco.org/schedules/schedules.asp
20251011225933.html  https://web.archive.org/web/20251011225933id_/https://ridepatco.org/schedules/schedules.asp
20251026084442.html  https://web.archive.org/web/20251026084442id_/https://www.ridepatco.org/schedules/schedules.asp
20251104213838.html  https://web.archive.org/web/20251104213838id_/https://www.ridepatco.org/schedules/schedules.asp
20251112074450.html  https://web.archive.org/web/20251112074450id_/https://www.ridepatco.org/schedules/schedules.asp
20251206080311.html  https://web.archive.org/web/20251206080311id_/https://ridepatco.org/schedules/schedules.asp
20251231201155.html  https://web.archive.org/web/20251231201155id_/https://www.ridepatco.org/schedules/schedules.asp
20260116093037.html  https://web.archive.org/web/20260116093037id_/https://ridepatco.org/schedules/schedules.asp
20260120180609.html  https://web.archive.org/web/20260120180609id_/https://www.ridepatco.org/schedules/schedules.asp
20260218011423.html  https://web.archive.org/web/20260218011423id_/https://www.ridepatco.org/schedules/schedules.asp
20260222160358.html  https://web.archive.org/web/20260222160358id_/https://www.ridepatco.org/schedules/schedules.asp
20260316055430.html  https://web.archive.org/web/20260316055430id_/https://ridepatco.org/schedules/schedules.asp
20260321163733.html  https://web.archive.org/web/20260321163733id_/https://www.ridepatco.org/schedules/schedules.asp
20260326230642.html  https://web.archive.org/web/20260326230642id_/https://www.ridepatco.org/schedules/schedules.asp
20260710170905.html  https://web.archive.org/web/20260710170905id_/https://www.ridepatco.org/schedules/schedules.asp
20260720153622.html  https://web.archive.org/web/20260720153622id_/https://www.ridepatco.org/schedules/schedules.asp
20260722141205.html  https://web.archive.org/web/20260722141205id_/https://ridepatco.org/schedules/schedules.asp
20260803061128.html  https://web.archive.org/web/20260803061128id_/https://www.ridepatco.org/schedules/schedules.asp
20260822233407.html  https://web.archive.org/web/20260822233407id_/https://www.ridepatco.org/schedules/schedules.asp
20260822233418.html  https://web.archive.org/web/20260822233418id_/https://www.ridepatco.org/schedules/schedules.asp
20260918234633.html  https://web.archive.org/web/20260918234633id_/https://www.ridepatco.org/schedules/schedules.asp
20261006020932.html  https://web.archive.org/web/20261006020932id_/https://www.ridepatco.org/schedules/schedules.asp
20261007005144.html  https://web.archive.org/web/20261007005144id_/https://www.ridepatco.org/schedules/schedules.asp
20261107022401.html  https://web.archive.org/web/20261107022401id_/https://www.ridepatco.org/schedules/schedules.asp
20261112002828.html  https://web.archive.org/web/20261112002828id_/https://www.ridepatco.org/schedules/schedules.asp
20261129180443.html  https://web.archive.org/web/20261129180443id_/https://www.ridepatco.org/schedules/schedules.asp
20261206091627.html  https://web.archive.org/web/20261206091627id_/https://www.ridepatco.org/schedules/schedules.asp
```
