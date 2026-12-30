# PATCO special schedules: the owner rule (`--policy owner`), v5

Code: `scripts/patco_build_feed.py --policy owner`. The builder calls `owner_decision`, `owner_units`,
`split_pair_item` and `merge_parsed_pair`. These in turn call `owner_analysis`, `owner_sequences`, `robust_key`,
`owner_pairing`, `nonmonotonic_keys` and `owner_alert_coverage` in `scripts/patco_special_diff.py`, and **(v5r4)**
`as_printed_slow_reading` (with `as_printed_in_printed_order` and `printed_order_bounds`), and **(v5r4 fix2)**
`printed_order_list` and `_near_slow_possible`.

The presets `v3i`, `v3i_guard`, `band_old`, `highlight_old` and `whole_old` are unchanged. Their outputs are
byte-identical to v4 (`out/v5/rule/before_after_corpus.txt`, `out/v5/rule/before_after_crafted.txt`). This file
replaces `out/v4/POLICY_OWNER.md` for the owner rule. Changes from v4 are marked **(v5)**.

## Inputs

- One PATCO special-schedule PDF, read by parser v3 (three independent readings of every cell).
  **(v5)** Two PDFs for one date also work when one has only westbound tables and the other only eastbound tables.
- The RailMe static GTFS folder that RailMe uses on that date.

Nothing else is used. The PATCO GTFS, the PATCO timetable and earlier special PDFs are not inputs.

## Before the rule: when nothing is published as TripUpdates

The gates are the same as in v3i, except where marked.

1. **Alert only, plus a human-check notification.** This happens when:
   - the three parser readings disagree on any cell;
   - the parser sets `human_check`;
   - the parse confidence is `fail` or `review`.
2. **Alert only.** This happens when:
   - the PDF title, the link text and the file name do not give one service date. **(v5)** For a split pair, all
     of these from both PDFs must agree. Otherwise nothing is published and the item is held for a human.
   - two PDFs are listed for one date and they are not a split pair (see "Two PDFs for one date"). This alert is
     whole-day.
   - the RailMe folder named in feedData is not the folder the builder used.
   - a direction that the PDF has has fewer than 20 trips. **(v5)** A direction with no table at all in the PDF is
     not gated: it stays exactly as RailMe.
   - **(v5)** two tables of one direction print different dates or weekdays in their titles (see (g)).
   - **(v5r2)** the block boundaries are uncertain (`order_uncertain`, whole-day alert, notification), in any of
     these cases:
     - keys go backwards next to a highlighted block (v5r1);
     - a first-cell correction (d2) moves a highlighted row, a neighbour, or a row printed next to a highlighted
       row past the printed row next to it, while the row as printed was in order, and the row's other cells are
       not one RailMe train (`owner_key_correction_reorders`). This is a typo printed in place or a train slowed
       right after its first station by more than the gap to the next train; the two readings give different
       blocks. **(v5r4)** For a non-highlighted row, "the other cells are one RailMe train" no longer clears it when
       the row can be read as printed (all three tests of (d3) hold, "regular" = an unclaimed RailMe train leaves
       exactly at the key as printed): a train slowed by exactly k headways has its other cells equal the RailMe
       train k headways later (synthetic N rows slowed by 2 headways: v5r3 published them wrongly).
       **(v5r4 fix1, adv5 r5 R5R1-02/R5R1-05)** Where the tables of a direction are put together (g), their rows
       are checked as ONE printed list (tables in printed order, then printed rows), so the last row of a table is
       compared with the first rows of the next one: a row slowed past a highlighted block that starts the next
       table is caught (before, each table was checked alone and such a row was published wrong, silently in
       `WBlate_n1_plain_rt+3_splitafterP__P_s+60`). Tables that are not put together keep one list each.
       **(R5R1-03)** The printed order is the order PATCO printed: when a column time goes backwards the parser
       re-sorts that table by departure and renumbers the rows (`pdf_printed_as_given`); the rule uses the printed
       row numbers it keeps (`printed_row`), not the parse order, so a slowed row the sort moved past the next train
       is still seen passing it;
     - a non-highlighted neighbour has exactly the key of the block row next to it and is not printed exactly as a
       RailMe train (`owner_block_neighbour_same_key`). A neighbour that is an exact RailMe twin is that train for
       certain: it is kept and the highlighted row is added (an extra train in the same minute, adv4 X4);
     - two highlighted copies of one train at a table join differ (`owner_table_join_near_repeat`, see (g));
       **(v5r4 fix1, adv5 r5 R5R1-05)** also when only one copy is highlighted and the two rows are that near only
       after (d2) corrected one of their first cells (as printed they leave more than 1 minute apart): a typo of
       one train printed twice, or a separate train slowed from its 2nd station that keeps its RailMe train; the
       two readings give different blocks (resolution `key_corrected` in the finding). **(v5r4 fix2, adv5 r5 r2
       R5R2-01)** Only when the second reading is possible (`_near_slow_possible`, the "later" and "in printed
       order" tests of (d3) on the plain copy): (d2) corrected the plain copy's OWN first cell to a LATER key, and
       its key as printed lies strictly between the rows printed around it in the direction's joined printed list
       (tables in printed order, then printed rows; rows already dropped left out). Otherwise (a first cell later
       than its next stations imply, a copy out of the joined printed order, or a correction of the highlighted
       copy only) it is one train printed twice: resolution `marked_kept`, the highlighted copy is kept and the plain
       copy dropped, as in v5r2..v5r4, and the PDF is published. Fix1 sent all of these to alert only: in the
       synthetic `jrep` family (2106 cases) 1690 PDFs that fix1 sent to alert only are published correctly again
       and 256 stay alert only, none wrong; the R5R1-05 case `WB15_n1_plain_rt+3_splitafterP__P_s+17` stays alert
       only;
     - **(v5r3, changed in v5r4)** a non-highlighted neighbour whose first cell (d2) corrected keeps a different
       RailMe train (or none) under the corrected key than under the key as printed, and the row can be read as
       printed: all three tests of (d3) hold (`owner_key_correction_pairing_differs`). This is the slow-zone case
       that stays in its printed place (adv5 round 3, U03a/U03b): a typo and a slowed train give different
       schedules. When a test fails, the row is a typo, the corrected key is used, and the PDF stays published
       (`owner_key_correction_read_as_typo`, info). Before v5r4 the PDF went alert only whenever the row's other
       cells were not one RailMe train, or the key as printed landed exactly on a RailMe train. That also sent
       first-cell typos of one or more headways (an hour digit such as 15:10 for 14:10, 20/30/40/50/60 min) to
       alert only: 47 r2 fuzz cases that v5r2 published correctly (adv5 round 4). **(v5r4 fix1, adv5 r5 R5R1-01)**
       The pairing "as printed" of a neighbour puts only THAT row at its key as printed; every other row keeps its
       corrected key. Before, all corrected neighbours were put at their printed keys at once, so a P row whose
       first-cell typo landed on N's departure took N's RailMe train in that pairing, N's two readings looked equal,
       and N's train was deleted with the block (published wrong, e.g. `EB15_n3_plain_rt+7__P_t+60__N_s+9`).
   - **(v5r1)** a later table of one direction starts just after midnight (`owner_table_after_midnight`).
   - **(v5r2)** a published row departs at or after 24:00 and the next date's RailMe service has a train of that
     direction by the row's last time minus 24 h (RailMe keeps Friday-night owls in Saturday's service, which this
     date's trip updates cannot delete), or the next date's service cannot be read (`owner_rows_after_midnight`).
3. **Nothing published.** If every PDF row equals a RailMe trip for that date, nothing is published.
   **(v5)** Only the directions the PDF has are compared.
4. **Typos.** PATCO's typos are published exactly as printed. They are listed in one "printed as given"
   notification for the PDF.

## The rule

**(a) RailMe blank.** If RailMe has no trip at all on the date, the whole PDF is used.

**(b) No highlight.** The whole PDF is also used when:
- no row or cell of the PDF is highlighted; or
- some cells are highlighted but no row is fully highlighted.

"The whole PDF is used" means:
- every RailMe trip of the date is deleted, in the directions the PDF has **(v5)**;
- every PDF row is added;
- a row identical to a RailMe trip is left alone, which gives the same result.

**(c) Highlighted blocks.** In every other case the PDF is handled block by block.
- **Order of rows (v5).** All tables of one direction are put together into one list. The list is ordered by
  key (see (d)), then by the table's position in the PDF, then by printed row. Before v5, each table was handled
  on its own, so a block at the end of a table had no next row (adv4 X1b).
- **Block.** A block is a run of consecutive highlighted rows in that list. If at least one row in the PDF is
  fully highlighted, a row with only some cells highlighted also counts as highlighted.
- **Neighbours.** P is the non-highlighted row just before the block, and N is the one just after it. If there is
  no such row, that side is open.
- **What changes.** Every RailMe train of that direction whose key is strictly after P's key and strictly before
  N's key is deleted. The exceptions are the RailMe trains paired with P and N (see (e)). Every row of the block is
  added.
- **What never changes:**
  - A non-highlighted row is never published.
  - Outside the block windows, RailMe stays exactly as it is.
  - A direction with no highlighted row stays exactly as RailMe.
  - **(v5)** A direction the PDF has no table for stays exactly as RailMe.
- **Fully highlighted direction.** This is one block with no neighbours. All RailMe trains of that direction are
  deleted, and every row is added.

**(d) The key of a train.**
- A train's key is its departure from the first station of its direction: Lindenwold westbound, 15/16th & Locust
  eastbound.
- If a row or trip does not serve that station, its key is the time at its first station minus the median
  running time from the first station of the direction. The median is taken over the PDF rows and RailMe trips of
  that day.

**(d2) Typo check on the first cell (v5).** A row's key is checked against the next two stations the row serves.
1. For each of those two stations, take its time minus its median running time from the row's first station.
   The medians come from the PDF's own rows. Each result is the key that station implies.
2. The first cell is treated as a typo only if both of these hold:
   - the two implied keys agree with each other within 1 minute;
   - the first cell's key is more than 2 minutes away from each of them.
   - **(majority step; v5r1, changed for non-highlighted rows in v5r4 fix2, adv5 r5 r2 R5R2-02)** for a
     highlighted row: more than half of the row's cells lie within 2 minutes of the key the 2nd station implies.
     When half or fewer do, the key is not moved, and the published row sends
     `owner_published_row_first_cell_suspect` (it is published as printed either way). For a row that is not
     highlighted (a block's P or N neighbour decides which RailMe trains are kept): the key is NOT moved only when
     more than half of the row's cells lie within 2 minutes of the FIRST cell's key (the first cell is right and the
     2nd and 3rd cells carry a 2-cell typo); otherwise it moves. Before fix2 the highlighted-row test applied to
     every row, so a neighbour with a first-cell typo AND a slow zone or drift over its later stations (half or
     fewer of its cells near the 2nd station's key, the rest near neither key) kept its typo key, was paired with
     the wrong RailMe train and published a wrong schedule, often with no notification (synthetic `tail`
     family, 1776 cases: 352 wrong in v5r2..fix1, 180 of them without a notification; with fix2 258 of them are
     published correctly, 90 go alert only with `owner_key_correction_pairing_differs`, and 4 stay wrong, see
     Known limits; 822 of its 830 fix1 alert-only cases are now published correctly, the other 8 stay alert
     only). The reviewers' "FIX C" applied the new test to highlighted rows too; that only changed notification
     kinds there (17 replayed command lines: `owner_published_row_first_cell_suspect` became
     `owner_published_row_key_corrected`), so highlighted rows keep the v5r1 test and its notification (v5r2 test
     F5b).
3. When it is a typo, the key moves to the key implied by the second station.

The printed times never change. A highlighted row with a typo is still published as printed.

On the 51 real parses (7746 rows), the check corrects no row and finds no row out of order
(`out/v5/rule/keyfix_scan.txt`). On the special-schedule rows (7369, without the regular timetable), no row
differs from the median running time at its 2nd or 3rd served station. The first difference is at the 4th, in one
row (`out/v5/rule/explore/stationdev.txt`).

**(d3) Typo or slowed train? (v5r4)** A non-highlighted row whose first cell (d2) corrected has two readings:
the corrected key (a typo in the first cell), or the key as printed (the row leaves at the printed time and is late
from its 2nd station on, as in a slow zone right after the first station). The reading "as printed" is possible
only when all three of these hold (`as_printed_slow_reading` in `patco_special_diff.py`):
1. **Later.** The corrected key is later than the key as printed. A train can be late from its 2nd station on,
   but not early: the correction is always more than 2 minutes, so a first cell later than its next stations
   imply would make the times run backwards along the row. Such a first cell is a typo.
2. **In printed order.** The key as printed lies strictly between the keys of the rows printed just before and just
   after the row in its own printed table (`as_printed_in_printed_order`). PATCO prints rows in departure order, so
   a slowed train sits where its printed departure belongs. **(v5r4 fix1, adv5 r5 R5R1-03)** "Printed" means the
   order on the PDF page: the parser re-sorts a table by departure when a column time goes backwards
   (`pdf_printed_as_given`), and a slowed train that meets or passes the next one is then moved; the test uses the
   printed row numbers the parser keeps (`printed_row`). Before fix1 the test (and the gate 2 reorder check) used the
   re-sorted order, which put such a row in its slowed place and published it wrong. Equal to the key of the row next
   to it is NOT in order, also when that row is highlighted (see Known limits, R5R1-04). For the row before, the smaller of its key as printed
   and its corrected key is used; for the row after, the larger. A row at the top or bottom of the list is open
   on that side, which counts as "in order". **(v5r4 fix2, adv5 r5 r2 R5R2-03)** Where the tables of a direction
   are put together (g), the rows around it are read in the direction's ONE joined printed list (tables in printed
   order, then printed rows; exact repeats and dropped near repeats left out; `printed_order_list`), as the gate 2
   reorder check does, so the first row of a table is compared with the last row of the table before it. Before
   fix2 each table was read alone here (the first row of a continuation table was open on its upper side). Tables
   that are not put together keep one list each. A typo of one or more headways (an hour digit, or 20/30/60
   minutes) lands at or past a printed neighbour row, so this test fails.
3. **Regular train.** The key as printed pairs a RailMe train (pairing as in (e), with the key as printed). The
   pairing delta must be 0. It may also be up to `OWNER_AS_PRINTED_DRIFT_MIN` (1 min) when the row's other cells
   are not one RailMe train. A non-highlighted row is a regular train; with no RailMe train at its printed departure,
   the reading "as printed" would be a train RailMe does not run.

If a test fails, the row is a typo: the corrected key is used. Where the two readings pair different RailMe trains,
this is reported with `owner_key_correction_read_as_typo` (info), which names the failed tests. If all three hold
and the two readings pair different RailMe trains, the PDF is alert only with `owner_key_correction_pairing_differs`
(gate 2). (d3) is used by that gate and by the exemption in `owner_key_correction_reorders`.

**(e) Boundary trains are never deleted (unchanged; matching kept).** Each neighbour row, P or N, is paired with
one RailMe train, and that train is kept.
1. **Exact twins.** Every PDF row first claims one RailMe trip identical to it.
2. **Nearest train.** A neighbour row without a twin takes the nearest unclaimed RailMe train whose key is
   within half the printed gap to the adjacent row on each side. The bound is inclusive. Ties go to the earlier
   key, then to the lower trip_id.
   - **(v5)** The gaps use the corrected keys, so a first-cell typo no longer moves the bound.

If no RailMe train is in that range, the neighbour is "unpaired". Every RailMe train inside the window is then
deleted, and the row is still not published. **(v5)** This now sends a notification.

**(f) Identical rows.** A highlighted row identical to a RailMe train that its window deletes gets no TripUpdate.
Only an exact match counts (publish tolerance 0).

**(g) Several tables for one direction (v5).**
- The tables are put together as in (c) unless their titles disagree. Titles disagree when:
  - both titles print a month/day (`12/2` or `DECEMBER 2`) and the two differ; or
  - both titles name weekdays and the sets of weekdays differ.
- A title that prints no date, such as "(continued)", never disagrees.
- If titles disagree, the tables are not put together. The PDF gets alert only, a whole-day alert, and the
  notification `owner_direction_tables_dates_differ`.
- On real PDFs, only PATCO's regular timetable has several tables for one direction (weekday, Saturday, Sunday),
  and its tables are correctly not put together (`out/v5/rule/keyfix_scan.txt`, date_conflicts 6).
- **(v5r2)** One train printed at both sides of a join with different times: two rows of different tables, next to
  each other in key order, whose keys are at most 1 minute apart. One highlighted and one not: the highlighted copy
  is kept and the plain copy dropped (`marked_kept`), except when only a (d2) correction makes them near and the
  plain copy can be a separate slowed train (`key_corrected`, alert only, gate 2; v5r4 fix1, narrowed in fix2).
  Both highlighted: alert only (`both_marked`). Neither: both kept (`both_kept`). Each case sends
  `owner_table_join_near_repeat` with its resolution. (Exact repeats were already counted once in v5r1.) Inside one printed table, two
  rows in the same minute stay two trains (see the tie case in gate 2).

## PDFs with one direction (v5)

- **One direction on a normal date.** The direction that is printed goes through the rule. The other direction
  stays exactly as RailMe.
- **One direction on a RailMe-blank date.** The printed direction is published as the whole PDF, and the
  notification `owner_direction_absent_blanked` is sent: RailMe will show no train in the other direction.
- **Whole-day alert.** A whole-day alert for a one-direction PDF names the direction ("for EASTBOUND trains").
  Like a one-direction windowed alert, it has a route and direction_id entity. It also keeps the agency entity,
  unless `--no-agency-entity-for-directional` is set.

## Two PDFs for one date (v5)

- **Split pair.** One PDF has only westbound tables and the other only eastbound tables.
  - They become one item: `split_pair_item`, built by `merge_parsed_pair`. Westbound comes first, in either listing
    order.
  - The parse gates are combined, so if either PDF fails a gate, the pair fails it:
    - all readings must agree;
    - human_check fails the pair if either PDF has it;
    - the worse confidence counts;
    - flags and warnings are put together.
  - The decision's file name is "A.pdf + B.pdf".
  - The alert links to PATCO's schedules page, because there are two PDFs.
- **Any other two PDFs**, including two PDFs with the same direction, are a conflict, as before v5: a whole-day
  alert, alert only.

## TripUpdates

These are unchanged, except the horizon.
- Each deleted RailMe train is published as DELETED with its RailMe trip_id.
- Each added row is published as NEW with every printed stop time, as scheduled times on NO_DATA stops.
- TripUpdates stay in the feed until 60 minutes after the last arrival of the service day.
- Horizons: alerts and TripUpdates are both published from yesterday to 7 days ahead. **(2026-12-30)** TripUpdates
  used to stop at tomorrow, so specials further out got only the "not reflected in RailMe" alert.

## Alerts

There is one alert per service date.

**Whole-day alerts.** These are:
- the classes in (a) and (b);
- block windows spanning 18 hours or more (rule unchanged);
- a conflict;
- (g);
- a failed self-check (see below).

**(v5)** When TripUpdates are published, a whole-day alert now lasts until the last deleted RailMe train has
arrived, if that is later than the last PDF arrival.

**Windowed alerts.** There is one window per block.
- The window runs from the block's first highlighted departure to its last highlighted arrival.
- At an open side (table start or end), the window covers the RailMe trains the block deletes there.
- **(v5)** Inside a table, if a deleted RailMe train would run entirely before the window, the window starts at
  that train's departure. If it would run entirely after, the window ends at that train's arrival. The widening
  is written in the decision's reasons.

**Coverage rule (v5).** Every RailMe train that the feed deletes must run at least partly inside an alert window
of its direction. "Partly inside" means its first departure to last arrival overlaps the window. A whole-day
alert covers the day.
- The builder checks this before publishing (`owner_alert_coverage`). If the check fails, it publishes no
  TripUpdates, a whole-day alert, and the error notification `owner_alert_coverage_violation`.
- The check never failed in the corpus, crafted or adversarial runs, because the widening above handles every
  case. An independent re-check found 0 deleted trains outside the alert after v5, against 5 cases before
  (`out/v5/rule/alert_cover_after.txt`, `alert_cover_before.txt`).

**Text, link and periods.**
- If only one direction has windows, or only one direction is printed on a whole-day alert **(v5)**, the header
  gets " - WESTBOUND" or " - EASTBOUND".
- The link is the PDF's URL. A conflict or a split pair **(v5)** links to the schedules page instead.
- The communication period and the deprecated active_period end at the end of the last impact window.

## Findings and notifications

A notification groups all notify-level findings of one PDF and date into one message.

| kind | level | when |
|---|---|---|
| `owner_neighbour_key_corrected` **(v5)** | notify | a P or N row's key was corrected by (d2) (v5r4 fix2: also when half or fewer of its cells lie near the 2nd station's key, unless most lie near its first cell) |
| `owner_keys_nonmonotonic` **(v5)** | notify | in a printed table, the key as printed or the corrected key goes backwards from one row to the next |
| `owner_neighbour_unpaired` | notify **(v5; was info)** | (e) found no RailMe train for a neighbour |
| `owner_direction_tables_dates_differ` **(v5)** | notify | (g) |
| `owner_direction_absent_blanked` **(v5)** | notify | a one-direction PDF on a RailMe-blank date |
| `owner_alert_coverage_violation` **(v5)** | notify (error) | the self-check failed |
| `owner_key_correction_reorders` **(v5r2)** | notify | see gate 2: alert only |
| `owner_block_neighbour_same_key` **(v5r2)** | notify | see gate 2: alert only |
| `owner_table_join_near_repeat` **(v5r2)** | notify | (g), near repeat at a table join; resolution `marked_kept` / `both_kept` (published) or `both_marked` / `key_corrected` (gate 2: alert only; `key_corrected` only when `_near_slow_possible`, v5r4 fix2) |
| `owner_rows_after_midnight` **(v5r2)** | notify | see gate 2: alert only |
| `owner_table_after_midnight` **(v5r1)** | notify | see gate 2: alert only |
| `owner_duplicate_row_ids` **(v5r1)** | notify | two printed tables restart their row numbering; rows are told apart by table |
| `owner_table_join_repeated_row` **(v5r1)** | notify | the same row printed at both sides of a table join; counted once |
| `owner_key_correction_pairing_differs` **(v5r3; v5r4: only when (d3) says the reading as printed is possible)** | notify | see gate 2: alert only |
| `owner_key_correction_read_as_typo` **(v5r4)** | info | a corrected neighbour whose two readings pair different RailMe trains, read as a typo because a (d3) test fails; lists the failed tests. Published (unless another gate applies) |
| `owner_table_join_close_rows` **(v5r3)** | notify | rows 2-3 min apart at a table join, one highlighted: both published; one train printed twice? |
| `owner_published_row_key_corrected` **(v5r2)** | notify | (d2) corrected a row that is published (highlighted, or any row in the whole-PDF classes); published as printed |
| `owner_published_row_first_cell_suspect` **(v5r2)** | notify | a published row's first cell is far from both keys its next two stations imply, but (d2) did not correct it because half or fewer of its cells lie near the key its 2nd station implies (highlighted-row majority step); published as printed |
| `owner_row_key_corrected` **(v5)** | info | (d2) corrected a row that is neither a neighbour nor published; used for ordering only |
| `owner_tables_merged` **(v5)** | info | the tables of a direction were put together |
| `owner_neighbour_nearest` | info | a neighbour kept a RailMe train that is not identical to it |
| `railme_static_drift` | info | outside every window, PDF rows and RailMe differ; nothing published. **(v5)** Counted only in the directions the PDF has |

These are unchanged from v3i: the parse-gate notifications, `human_check`, and "printed as given".

## Constants

| name | value | used for |
|---|---|---|
| publish tolerance | 0 min | only an exact twin is left alone |
| MIN_TRIPS_PER_DIRECTION | 20 | gate 2, for directions the PDF has |
| WHOLE_DAY_SPAN_MIN | 18 h | windows spanning this much become a whole-day alert |
| TU_GRACE_MIN | 60 min | how long TripUpdates stay after the day's last arrival |
| pairing bound | half the printed gap, inclusive | (e) |
| KEY_FIX_STATIONS **(v5)** | 2 | the stations after the first that (d2) checks |
| KEY_FIX_TOL **(v5)** | 2 min | the first cell must be more than this away from each implied key |
| KEY_AGREE_TOL **(v5)** | 1 min | the implied keys must agree within this |
| OWNER_NEAR_REPEAT_MIN **(v5r2)** | 1 min | rows this close at a table join are one train printed twice |
| OWNER_JOIN_CLOSE_MIN **(v5r3)** | 3 min | rows this close at a table join (one highlighted) are notified |
| OWNER_AS_PRINTED_DRIFT_MIN **(v5r4)** | 1 min | (d3) "regular": the largest pairing delta for the key as printed, only when the row's other cells are not one RailMe train |

## Known limits

- **Slow zone right after the first station (v5; corrected in v5r2).** Suppose a row is really slower from the 2nd
  station on, for example +4 minutes from Ashland. Then (d2) takes the first cell as a typo and moves the key. When
  the shift is smaller than the gap to the next train, the row keeps its place, and the published schedule is still
  right: the pairing still finds a neighbour's RailMe train (test 1j in `out/v5/rule/unit_tests_v5.txt`), and a
  highlighted row is published as printed with `owner_published_row_key_corrected`. When the shift is larger than
  that gap, the moved key passes the next row and the schedule would be wrong (adv5 round 2, cases T10a, T10c,
  T03b: a phantom train or a missing one). Since v5r2 that case is alert only with `owner_key_correction_reorders`.
  **(v5r3)** The shift can also leave the row in its printed place and still change which RailMe train a
  neighbour keeps (adv5 round 3, U03a/U03b, +9 to +20 min): that case is now alert only with
  `owner_key_correction_pairing_differs`. A shift that changes neither the order nor the pairing publishes the
  right schedule either way. No real PDF has a slow zone that close to the first station.
  **(v5r4)** Both gates now send a PDF to alert only just when (d3) says the row can be read as printed. A typo and a
  slowed train still cannot be told apart when the typo puts the first cell earlier, onto a RailMe train, without
  reaching the row printed before it. Example: an N row whose first cell is one headway early, after a block whose
  last row was moved earlier (synthetic `*_blk-3_N_typo-<headway>`, 12 cases). Those PDFs stay alert only, as in
  v5r3; v5r2 published them correctly. (d3) assumes PATCO prints rows in departure order (v5r4 fix1: the order of
  the PDF page, also when the parser re-sorted the table). Two more cases pass the order test: a row printed in the place its typo implies (as in v5 X3b re-sorted), and a row at the top or bottom of
  its table (open on that side). They go alert only just when the typo is earlier than the next stations imply and
  lands on a RailMe train. A later typo such as X3b's always fails "later" and is published. If the as-printed
  reading is right but RailMe's own train is off by more than 1 minute (or by 1 minute while the row's other cells
  equal one RailMe train), (d3) reads the row as a typo. This is RailMe static drift on that row. It is published with
  `owner_neighbour_key_corrected` (notify) and may keep the wrong RailMe train.
  Evidence: `scripts/v5r4_rule_tests.py`, which writes the grid table to OUT_DIR/synthetic_table.txt; run in
  `out/v5/r4fix/rule/final/`. With 10/15/20/30/60-min headways, both directions, P and N, and the block retimed
  +3 or -3 min, the 328 cases give: 228 typos that (d3) can rule out, all published exactly as the clean PDF (v5r3:
  68 of them alert only); 12 ambiguous typos, alert only; 88 true slow zones, 12 published correctly and 76 alert
  only. None is wrong (v5r3: 16 slow zones wrong; v5r2: 72).
- **A slowed row printed in the same minute as the extra train before it (adv5 r5 R5R1-04, v5r4 fix1: kept).** The
  order test of (d3) is strict: a non-highlighted row whose first cell equals the key of the row printed just before
  it is read as a typo, also when that row is highlighted. Synthetic `*_xsame_*_N_s+<k>` (an inserted highlighted
  train printed in the same first-station minute as a really slowed N row) is therefore published wrong, with
  `owner_neighbour_key_corrected` / `owner_neighbour_unpaired` (notify); v5r3 sent it to alert only. Counting a tie
  with a highlighted row as "in order" (the reviewer's suggestion) was tried in fix1 and rejected: the same picture
  is far more often the highlighted row's time copied into the next row, e.g. r2 fuzz F0467 (highlighted 17:25, then
  a regular row printed 17:25, 17:46, 17:47, ...; the 17:45 train runs), one of the 47 typo cases that must stay
  published byte-identical to v5r2; with the tie rule it went alert only. Two trains of one direction cannot leave a
  station in the same minute on PATCO's line, so the as-printed reading of such a row is not plausible either.
- **Same typo in the 1st and 2nd cells (adv5 round 3, U02b/U02c).** The 2nd and 3rd stations then disagree, so
  (d2) cannot correct the key. On a real parse the parser flags the row (`nonmonotonic_trip`, a notification), so
  it is not silent, but the published schedule can be off by one train.
- **Whole-row shift.** If a whole neighbour row is shifted (every cell off, as in crafted N2 +11), (d2) cannot
  see it. The row is unpaired, and since v5 that sends a notification.
- **Typo in a highlighted row.** It is published as printed, by owner decision. (d2) only fixes its place in the
  order, and the out-of-order notification is sent (`out/v5/rule/cases_v5_stdout.txt` X3d). **(v5r2)** Every
  published row with a first-cell typo now sends `owner_published_row_key_corrected` (also in the whole-PDF
  classes), and a published row whose first cell disagrees with both next stations without being corrected sends
  `owner_published_row_first_cell_suspect`. A typo shifted by the same amount in the 1st and 2nd cells still cannot
  be seen.
- **Neighbour typo the size of its slow zone (adv5 r5 r2, v5r4 fix2: remains).** A non-highlighted neighbour whose
  first cell is a typo AND whose later stations are slowed by about as much as the typo (within 2 minutes), e.g.
  synthetic `WB7_n1_rt+3__N_typo+7__N_tail+5m7` (first cell one 7-minute headway late, +5 min from the 7th station
  on): more than half of its cells then lie near the first cell, so (d2) keeps the typo key (the 2-cell-typo
  reading) and the neighbour keeps the wrong RailMe train. 4 of the 1776 `tail` cases; 2 send
  `owner_neighbour_unpaired`, and on a real parse all 4 carry the parser's `nonmonotonic_trip` flag, so each is
  notified (`pdf_printed_as_given`, "published as printed"; `adv5/r5_r2_rule/tools/rtcal.py`). Two anomalies in one
  non-highlighted row; 0 of the 7746 real rows.
- **RailMe drift on a slowed neighbour (adv5 r5 r2 R5R2-04: no change).** (d3) "regular" allows at most 1 minute
  between the key as printed and the RailMe train. When RailMe's own train is further off (e.g.
  `wayback_schedules__TW_2026-12-05_SilverSleigh|b0|flat|N24|slow+10`: RailMe 5 minutes off the PDF on that
  day), a really slowed neighbour is read as a typo and published with `owner_neighbour_key_corrected` and
  `owner_neighbour_unpaired` (notify): wrong, not silent (the drift limit described in the first item above).
- **Neighbour slowed from its 2nd station, delay growing (adv5 r5 r3 R5R3R-01, v5r4 fix3: accepted cost of the
  fix2 majority step).** A non-highlighted neighbour that is really slowed from its 2nd station and slowed further
  on its later stations (+s from station 2, then +g more on the last stations) has fewer than half of its cells near
  its first cell, so (d2) moves its key and the dual-key check sends the PDF to alert only
  (`owner_key_correction_pairing_differs`, `ro` or `tie`). v5r2, v5r3 and fix1 published these correctly. The cells
  alone cannot tell this from a first-cell typo plus a slowed tail, which fix1 published WRONG and silently (the
  fix2 `tail` family: 258 WRONG→OK, 90 WRONG→alert only). Alert only is the safe side of that trade. Reviewer
  growing-slow grid: 6456 such cases alert only (390 without a parser flag), none wrong. No buildable corpus PDF is
  affected: all 60 give the same owner output as before fix2.
- **Two corrected neighbours out of order (adv5 r5 r3 R5R3R-02: not fixed, documented).** Two adjacent rows both
  corrected by (d2), whose corrected keys go backwards (a non-highlighted N slowed from its 2nd station past an N2
  with an earlier first-cell typo), can publish a wrong schedule. Example: fuzz case 7892, where the running RailMe WB
  08:50 train is deleted. It is notified (`owner_neighbour_key_corrected`, `pdf_printed_as_given`), not silent. A
  one-line fix (count a both-corrected pair in the "keys go backwards" gate) was tried in fix3 and reverted
  (review R5R4R-01/02):
  - it never reaches production parses, because such a pair also makes the 2nd-station column go backwards, so
    the parser flags `row_order` and re-sorts the table before the rule sees it;
  - on the parses it does reach, it sends more correct PDFs to alert only (63 in a two-row fuzz) than it fixes (8).

  A printed-order variant scoped to block edges (reviewer copy `adv5/r5_r4_rule/x4`, not adopted) would catch the 8
  at a cost of 5. The picture needs a train to overtake the next one, which PATCO's two-track line cannot run. No
  real parse has a row corrected by (d2): 51 parses, 7746 rows.
- **RailMe drift with a growing slow zone (adv5 r5 r3 R5R3R-03).** The R5R2-04 drift limit above also covers a
  neighbour whose slow zone grows: on the Silver Sleigh day (RailMe 5 minutes off), 12 reviewer cases (blocks b0/b2,
  gslow +7/+14/+15) are published wrong with `owner_neighbour_key_corrected` and `owner_neighbour_unpaired`
  (notified). fix1 and v5r2 published them correctly.
- **Near repeats at a table join (adv5 r5 r3 R5R3R-05, pre-existing in every version).** When the row before or
  after a block is printed twice at a table join and one copy is slowed by about one headway, the schedule is
  published wrong (192 reviewer cases), each notified (`owner_neighbour_key_corrected`, `owner_table_join_close_rows`
  or `owner_keys_nonmonotonic`).
- **One-direction PDF with no highlight.** It counts as "no highlight at all", so the whole PDF replaces RailMe
  for that direction. In the Silver Sleigh test with only the eastbound table (X7b), 24 RailMe EB trains are
  replaced by 36 PDF rows. With both tables, eastbound stays as RailMe.
