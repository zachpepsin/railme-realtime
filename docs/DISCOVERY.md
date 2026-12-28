# Discovery to builder hand-off (schema `patco-discovery-handoff-1`)

Producer: `patco_discover.discover()` (version `discover-2`), written by the fetch layer to `<state-dir>/discover_result.json`.
Date rule: `patco_dates.decide_service_date()` (rule `patco-dates-1`). The builder should call the same function and must not re-implement it.

All paths below are under `/private/tmp/claude-502/s/501699055294/scratchpad`.

## 1. Top level of the result

| field | meaning |
|---|---|
| `version`, `handoff_schema`, `date_rule` | `discover-2`, `patco-discovery-handoff-1`, `patco-dates-1` |
| `fetched_at` | fetch time (America/New_York offset). The date rule uses it as the year-inference reference. |
| `page_status`, `authoritative` | `publish` is complete only when `authoritative` is true (`ok`, `ok_empty`, `ok_undated_only`, v5r4 fix2 `ok_unlinked_only`). When it is false (page not understood, fetch failed, pointer-only page, truncated page, or (v5r2) `dated_items_without_links`), `publish` and `publish_by_date` are empty (v5r2: also for a truncated page, which before v5r2 still listed its entries) and discovery withdrew nothing. The builder must then keep its previous output unchanged. v5r2: `dated_items_without_links` = the page lists a dated item (yesterday or later) without a usable link, its date is not covered by any item with a link, and no item has a link (v5r4 fix1, adv5 r5 F2: "or that date was published before" is gone; with at least one linked item such a line keeps the page authoritative and carries the file published for its date, (d) below; v5r4 fix2, adv5 r5 r2 R5R2W-01: with NO linked item too, when every such line's date has a tracked file (or a tracked file the owner suppressed, state `owner_suppressed`) and no undated text line or pointer stands next to them: page status `ok_unlinked_only`, authoritative, the file carried as in (d), so the suppress file works; still `dated_items_without_links` for a line whose date has nothing published, or next to an undated note such as "Check back later" (v5r2 A2); a dated line that says there is no special schedule, i.e. matches `EMPTY_RX` "None at this time" / "normal schedule in effect" / "no special schedule(s)" / v5r4 fix1 (adv5 r5 I1) "regular schedule(s) (is/are) in effect" / "cancel(l)ed" / v5r4 fix2 (R5R2W-06) "postponed" (not "postponed from ..."), is not an item without a link at all: info note `nospecial:<sha12>` (code `dated_item_no_special`), and a tracked file of its date is withdrawn as in (a)); an href that cannot be a URL (an unbalanced `[` in the host, characters outside RFC 3986 in the authority, a port that is not 1 to 5 ASCII digits in 1..65535 (v5r4), `#`, `javascript:`, none) counts as no link. A non-authoritative page raises one issue key, `page:not_authoritative` (from the 3rd run in a row), whatever the status; the status is in its message. v5r4 fix2 (adv5 r5 r2 R5R2W-02): on the FIRST such run when the page arrived whole (not truncated, not an empty fetch), its special section was found (`dated_items_without_links`, `pointer_only`, `heading_without_items`) and the frozen feed still holds a special for today or later; the message names those specials and says the suppress file takes effect on the first run that understands the page. An emptied list (`<UL></UL>`, empty `<LI>`; `sections[].empty_list`) is no longer `heading_without_items`: it reads like "None at this time." (`ok_empty`), so tracked files are withdrawn as in (a). v5r4 (adv5 r4, carry instead of freeze): the v5r3 statuses `withdrawal_unconfirmed` and `special_section_changed` are gone (never produced). A file that disappears from the Special Schedule(s) section no longer makes the page non-authoritative; if it is TRACKED (handed to the builder on the previous run, a publishable status, a service date from today (v5r4 fix1: from yesterday for (b) and (d)) through the PREVIOUS run's date + `horizon_days` (cfg, default 7; `patco_hourly.py --horizon-days N`, N >= 0, 0 = today only, a negative N is refused; v5r4 fix1, adv5 r5 F6/I5: measured from the previous run, so a file beyond the horizon that the feed never had is never carried into it) and not a link to the regular timetable (v5r4 fix1, adv5 r5 F3/F4/F8: `timetable_urls`: a link whose FILE NAME says timetable, or whose text says "timetable" unless the same file (`norm_url`) is listed with a date in the special section or was handed off with a publishable status; v5r4 fix2 (adv5 r5 r2 R5R2W-03): the file-name rule no longer overrides either when the file was handed off with a publishable status, or is listed on a dated section line that states the file name's date (TimetableLCDs_Sunday_2026-12-27.pdf on "Sunday, December 27, 2026"), does not announce the regular schedule ("Normal (weekday) schedule") and is not a regular timetable the previous run saw: it stays a special, with issue `ttname:<url>` (code `special_named_timetable`); the state's `known_timetables` / `base_timetable` no longer exclude a handed-off file)) it is CARRIED: re-emitted in `publish` / `publish_by_date` as the same hand-off it was, with the extra field `carried` (section 3), and every other file of the page (new ones too) is processed normally in the same run. (a) Gone from the page entirely: `carried.reason` `withdrawal_pending` while it has been missing on fewer than `withdraw_confirm_runs` (cfg, default 2) authoritative runs in a row; on the 2nd it is withdrawn (`change` withdrawn, not in `publish`). Issue `wd:<url>` opens on the first missing run (its message says the file is still published this run and is removed if still missing next run); after the withdrawal it stays open while the date is today or later and no other listed file covers the date, and closes when the file is listed again, another listed file covers the date, or the date has passed. (b) Still linked on the page but only outside the section (an `<hr>`, a sub-heading or a bold label cut the scan short, or PATCO moved it into a news note): `carried.reason` `outside_section`, carried for as long as it stays linked (until its date has passed), issue `page:section_changed` (notification code `special_section_changed`) on every such run; the message says the file is still published and how to stop it (the suppress file). The live fetch layer conditional-GETs such tracked URLs too (`candidate_urls(..., prev_state, today, horizon_days)`), so their bytes stay current. (d) v5r4 fix1 (adv5 r5 F2): its date is still listed in the section, but as a dated line WITHOUT a link (e.g. "Sunday, December 27 - schedule coming soon"): `carried.reason` `listed_without_link`, carried for as long as that line stays (through yesterday, as (b)), with the `nolink:<sha12>` issue, whose message (and field `urls`) names the carried file, says it is STILL PUBLISHED and how to stop it (the suppress file); state `listed_nolink_runs` {url: n}. A link that comes back ends the carry (the file is listed again). v5r4 fix2 (R5R2W-05): a dated line whose only links are the advisory links handed off with the tracked file of its date ("Sunday, August 23, 2026 \| Service Advisory: <news page>" after the PDF link was removed) is such a line too (its `nolink:` message names the advisory links), not a new alert-only document that replaces the file. (c) Owner override: cfg `suppress_urls` (`patco_hourly.py --suppress-file PATH`, a JSON list of URLs, optional; UTF-8, a byte-order mark is accepted). v5r4 fix1 (adv5 r5 I3/I4): an invalid file (not a JSON list of strings, unreadable; v5r4 fix2, R2I-01: also an entry with a lone surrogate escape such as `"\udc80"`) = issue `patco-hourly:suppress_file_invalid` and the run goes on with the LAST VALID list (`<state-dir>/suppress_last_valid.json`, written each time the file loads; none yet = empty list; run_summary `inputs.suppress_file_fallback`), no longer exit 2. v5r4 fix2 (R2I-03): a MISSING file is treated the same way (issue `patco-hourly:suppress_file_missing`, the last valid list is used; to suppress nothing write `[]`). The suppress file takes effect on the first run whose page is understood: on a run that is not understood nothing is published or withdrawn (known limit). v5r4 fix2: a tracked file dropped by suppress is kept in state `owner_suppressed` {url: date} while its URL stays in the list and its date is yesterday or later: a dated line without a link for that date stays understood, its `nolink:` note becomes info, and the entry is not reported as unmatched. Feedback per entry (v5r4 fix1, adv5 r5 F9/I4): an entry that is not an absolute http(s) URL = issue `supbad:<sha12>` (code `suppress_entry_invalid`); an entry that matches no file listed, linked or tracked this run = `supnone:<norm_url>` (code `suppress_entry_unmatched`), info, raised to an issue when it differs only in letter case from such a file or while a file is carried this run. A suppressed URL (compared with `norm_url`: http/https, `www.`, %-encoding; a URL written without its scheme matches too) is treated as not listed anywhere: it is not fetched (v5r4 fix1, adv5 r5 F9: a suppressed regular-timetable link is not fetched either), never carried, never published (`change` suppressed, info note `sup:<url>` 'suppressed by the owner'); a suppressed file still listed in the section stays in `items` with status `suppressed_by_owner`, so the page still counts as understood. Any other previous file that disappears (already past, beyond the horizon, not published, a regular-timetable line) is dropped as before with an info note (no carry, no issue, no debounce); a tracked file whose date is now covered by another file listed in the section is `replaced`, as before. Missing-run counters reset whenever the URL is listed in the section again, on any run (also on a non-authoritative one); a non-authoritative run carries them unchanged and withdraws nothing. A `withdrawal_pending` file whose date has become yesterday is no longer carried and its issue resolves (no message claims publication after the date). v5r4 fix1 (adv5 r5 F5): an `outside_section` / `listed_without_link` file is carried through yesterday too (the service day's trains after midnight; the hand-off keeps entries from yesterday on), with its issue; the run after that drops it. Section layout (v5r4 fix1, adv5 r5 F1): an `<hr>`, a non-special sub-heading or a heading-like bold label between the special heading and its FIRST item, inside the heading's own container, is skipped when a dated link follows in that container (info `cut:<n>`, code `section_layout_cut_skipped`), so the items after it are in the section (before, the section ended there: `heading_without_items`, a frozen feed); the same cut after the first item still ends the section (case (b)). The `outside:<url>` message says "not published" only on an authoritative page; on a page that is not understood it says the published feed is left as it was. State keys (diagnostics): `handoff` {url: what the next run needs to re-emit the entry: service_date, status, mode, sha256, kind, href, link_text, label, advisory, meta}, `withdraw_pending` {url: n}, `outside_runs` {url: n}, `withdrawn` {url: {service_date, others, missing_runs}}, v5r4 fix1 `listed_nolink_runs` {url: n} (only when not empty), v5r4 fix2 `owner_suppressed` {url: date} (only when not empty) and `handoff_fetched_at` (time of the last authoritative run, which built `handoff`; the tracked horizon counts from it, R5R2W-04; a state without it uses `fetched_at`). v5r4 fix2 (R5R2W-03): `changes` gets an entry `{change: unpublished, url, service_date, status}` when a file handed off last run is still listed but its status is no longer publishable (e.g. it now reads as the regular timetable). A dated non-timetable PDF linked outside the section that is not listed in the section in any form (`norm_url`), not carried and not suppressed, and whose FILE NAME has a full date of today or later, raises `outside:<url>` and is not published (0 hits on the 141 archived pages). |
| `publish` | one entry per file to publish, sorted by (`service_date`, `url`). See section 3. |
| `publish_by_date` | one entry per service date, sorted. It holds the same file entries, grouped. See section 2. |
| `notifications`, `issue_keys` | owner notifications (severity `issue` = open or update the GitHub issue with that stable key; `info` = log only) |
| `items`, `groups`, `state`, ... | diagnostics and the state for the next run (the builder does not need them) |

Dates older than yesterday (New York) never appear in `publish` or `publish_by_date`.

**v5r4 fix3 (adv5 r5 round 3, settled after two reviews of the fix).**
- A tracked file that is no longer listed in the special section but is still linked elsewhere on the page is
  always carried as `outside_section` (`page:section_changed` issue, with the suppress file named), whatever the
  section now says. That includes "None at this time.", a dated "... cancelled" line, and "Normal Schedule in
  Effect".
  - Two earlier versions withdrew such a file when the section said there was no special. Both reviews showed a
    layout cut right after that wording (an `<hr>`, a sub-heading or a bold "UPCOMING:" label, with the real
    specials below it) would then withdraw real specials, and the owner could not undo it. On the 141 real layouts
    with such a cut inserted, that kept 0 of 143 specials. Carrying keeps all of them, as before fix3.
  - A wrong carry can be undone with the suppress file; a wrong withdrawal cannot.
  - Yesterday's file is carried the same way, for its after-midnight trains.
- A dated line without a link that says there is no special for its date ("... cancelled", "regular schedule in
  effect", "postponed") withdraws that date's file when the file is linked nowhere else (as before). If it is still
  linked, the file stays carried, and the `nospecial:` note becomes an issue saying it is STILL PUBLISHED and naming
  the suppress file.
- A confirmed withdrawal's `wd:` issue also closes when the file is listed again, in any URL form, while the owner
  suppresses it.
- A published file whose line keeps its link but says there is no special ("Thursday, December 31, 2026 -
  CANCELLED", also inside the link text or next to an icon link) is still published as listed. Wording like "select
  trains cancelled" can describe a real special. It raises the issue `cxl:<url>`, which names the suppress file.
  - It applies only to files in `publish` (not a superseded original next to its `_Rev1`).
  - It does not fire when another date stands before the wording in the line's text (another line merged into the
    item). A date after it, as in "CANCELLED, rescheduled to Saturday, January 9", is part of the cancellation and
    still counts.
  - On the 141 archived pages it fires 0 times.
- Carry messages for an entry whose date is yesterday say it is kept only for that service day's after-midnight
  trains.

**Known limits (discovery).**
- State is keyed by URL. If one PDF were listed for two dates, removing one line would drop that date without a
  carry or change entry (adv5 r5 r3 R5R3W-02). None of the 244 section PDF links on the 141 archived pages is used
  for two dates.
- A dated line without a link that says the special was rescheduled ("... rescheduled to January 8") keeps the old
  file carried as `listed_without_link` while the line stays. The `nolink:` issue names the file and the suppress
  file (R5R3W-06).
- If the discovery state is lost while a file is `withdrawal_pending`, the next understood run drops it without a
  change entry or a withdrawal issue (R5R3W-07). The hosting workflow keeps the state in the GitHub Actions cache,
  restored on every hourly run; it is lost only if that cache entry is evicted (7 days unused) or deleted.

## 2. `publish_by_date[]`

| field | meaning |
|---|---|
| `service_date` | `YYYY-MM-DD`. Decided by the date rule. For an alert-only date conflict it is the link-text date. |
| `mode` | `pdf` (every file may give trip updates), `alert_only`, or `mixed` (for example a split whose one direction is alert-only) |
| `trip_updates_allowed` | true only if every file of the date allows it |
| `alert_only_reasons` | sorted codes from the files (see section 4) |
| `date_status` | the weakest date status among the files (order: agreed, agreed_majority, single_source, conflict_alert_only, conflict_hold, undated) |
| `date_notes` | every file's date notes, each with its `url` |
| `group.status` | `single`, `split_by_direction` (each file covers exactly one direction; use both), or `multiple_documents` (different documents for one date; one whole-day alert, an issue is raised) |
| `group.urls` | files used for the date (after revisions and duplicates are removed) |
| `group.directions` | `{url: [directions]}`: which URL covers which direction |
| `group.revisions` | `[{url, rev, superseded_by}]`: older revisions not used |
| `group.revision_chosen` | `[{url, stem, rev}]`: the revision kept when older ones were listed |
| `group.duplicates` | `[{url, duplicate_of, why}]`. `why` is `same_bytes` (for example ridepatco and drpa copies) or `same_url` (for example a raw and a %-encoded href) |
| `group.superseded` | legacy: every listed file of the date that is not used (revisions plus same-bytes duplicates) |
| `group.unpublished` | `[{url, status}]`: used files that are held, for example `hold_new_host` |
| `files` | the `publish` entries of this date |

## 3. `publish[]` (and `publish_by_date[].files[]`)

| field | meaning |
|---|---|
| `service_date` | as above |
| `url` | the listed URL, percent-encoded (raw spaces become `%20`; existing `%XX` are kept). This is the key used everywhere. |
| `href` | the href exactly as it appears on PATCO's page |
| `final_url` | URL after redirects. It is the `https://` form when an `http://` link was upgraded. |
| `sha256`, `bytes`, `http_status`, `kind` | from the fetch (`kind` is decided by magic bytes) |
| `local_path` | absolute path of the cached bytes (`<state-dir>/files/<sha256>/body.bin`), or null when offline or not fetched |
| `stale` | true when the last good copy is served after a fetch error |
| `meta_error` | PDF text extraction failed (then `status` is `pdf_meta_failed`) |
| `link_text`, `label`, `title` | link text, the item's other text, and the PDF title line |
| `mode`, `trip_updates_allowed` | `pdf` / true: build the alert and the trip updates. `alert_only` / false: whole-day alert only. |
| `alert_only_reason` | null or a code from section 4 |
| `status`, `status_group`, `group_status` | item status, `use` or `use_alert_only`, and the date's group status |
| `directions` | directions this file covers |
| `date` | the full `decide_service_date` result (section 5) |
| `date_sources` | legacy `{source: date}`, the same as `date.sources` |
| `advisory` | other links of the same item (news pages, ...) |
| `change` | `new`, `content_changed` or `unchanged` |
| `carried` | v5r4: present only on a carried entry: `{"reason": "withdrawal_pending" \| "outside_section" \| "listed_without_link" (v5r4 fix1), "missing_runs": n}` (section 1). Everything else is the entry as it was handed off before (link text, label, href, advisory, file metadata; fresher metadata from this run's fetch wins; no metadata gives `alert_only`). Entries that are not carried have no `carried` key. |

## 4. Item status: precedence and effect

The first status that applies wins:

| # | status | when | published as |
|---|---|---|---|
| 1 | `skip_regular_timetable` | page text hashes match the timetable, the link is the timetable link, or the text says "normal schedule" | nothing (info note) |
| 2 | `undated` | date rule `undated` (no title or link date; a filename date alone never counts) | nothing (issue) |
| 3 | `hold_date_conflict` | date rule `conflict_hold` | nothing (issue) |
| 4 | `unfetched` / `fetch_failed` / `not_pdf` | no bytes (dry run), HTTP or network error, or not a PDF | alert only (fetch_failed: issue after 2 runs; not_pdf: issue) |
| 5 | `pdf_meta_failed` | the PDF could not be read by the metadata child, so its title is unknown and the regular-timetable check could not run | alert only; issue after 2 runs; retried every run |
| 6 | `date_conflict_alert_only` | date rule `conflict_alert_only` | alert only on the link-text date (issue) |
| 7 | `ok` / `ok_title_disagrees` / `ok_no_title_date` | date decided; the title is in the basis / the title was outvoted by link text plus filename (issue) / the PDF has no dated title | `pdf` (trip updates allowed) |
| - | `hold_new_host` | only with cfg `hold_new_hosts: true` | nothing (issue) |
| - | `suppressed_by_owner` | v5r4: the URL is in cfg `suppress_urls` (`patco_hourly.py --suppress-file`) | nothing (info note `sup:<url>`); never carried |

For `multiple_documents` every file is `use_alert_only`, `alert_only_reason` is `multiple_documents`, and one whole-day alert is sent.

## 5. The date rule (`patco_dates.decide_service_date`)

The call is `decide_service_date(title, link_text, filename, ref, item_text=None, policy="alert_link_date")`.

- `title` is the raw PDF title text. Do not pass a parser's `service_date`, which may already be a filename fallback.
- `ref` is `fetched_at`.
- `item_text` is the item label. It stands in for the link text only when the link text has no date.

How the date is decided:

1. If the title and the link text agree, that is the date. A different filename date becomes an info note.
2. Otherwise, any two sources that agree decide the date. If the link text disagrees, that is an info note. If the PDF title disagrees, that is an issue, but the date is still decided.
3. A date from the title alone or from the link text alone counts. A filename date alone gives `undated`.
4. If no two sources agree, the result is `conflict_alert_only` on the link-text date, or `conflict_hold` under `policy="hold"`. A conflict with no link-text date at all is always `conflict_hold`.

Result fields:

- `service_date`, `status`, `decided`, `action` (`publish`, `alert_only` or `hold`) and `trip_updates_allowed`
- `notify`, `basis`, `dissent`, `sources`, `page_text_source`
- `found` (per source: matched text, date, stated weekday, explicit or inferred year, mismatch flags)
- `notes`: `[{code, severity, message}]`. The codes are `title_weekday_mismatch`, `link_weekday_mismatch`, `date_out_of_window`, `filename_date_differs`, `link_date_differs`, `title_date_differs`, `title_only`, `link_text_only`, `filename_only`, `no_date`, `date_conflict` and `conflict_without_link_date`.

Year inference uses the date nearest to `ref` inside [ref-14 d, ref+120 d], with past dates counted double and the weekday checked. Only the first three letters of a weekday are read, so typos such as "SUNDAYY" and "Tueday" are tolerated. The unit tests cover all 64 title/link/filename combinations under both policies (`/private/tmp/claude-502/s/501699055294/scratchpad/scripts/disc_unit_tests.py`, `DateRuleTests`).

## 6. How the builder should consume it

```python
res = json.load(open(state_dir + "/discover_result.json"))
if not res["authoritative"]:
    keep the previous feed; stop
# v5r4: carried entries (f.get("carried")) are normal entries: build them exactly like the others
for day in res["publish_by_date"]:
    if day["group"]["status"] == "multiple_documents" or not any(f["trip_updates_allowed"] for f in day["files"]):
        one whole-day alert for day["service_date"]            # reasons: day["alert_only_reasons"]
        continue
    for f in day["files"]:                                     # single: 1 file; split_by_direction: 1 per direction
        if f["trip_updates_allowed"]:
            parse f["local_path"]; apply the owner rule to the directions in f["directions"] only
        else:
            alert only for f["directions"]
    # optional cross-check with the builder's own parse (same function, same answer expected):
    # patco_dates.decide_service_date(parsed["title"], f["link_text"], f["url"], res["fetched_at"] as datetime,
    #                                 item_text=f["label"])["service_date"] == day["service_date"]
```

## 7. Example from a real run (replay, no network)

How the example was made:

- **Inputs:** the live schedules.asp captured on 2026-12-25 00:51 UTC (`patco/live/schedules.asp.html`) and the PDFs and metadata fetched by live run 1 on 2026-12-26 (`out/discovery/live_run_1/file_index.json` and `files/`, copied to `out/v5/discovery/live_replay/cache/`).
- **Command:**
  ```
  venv/bin/python -I scripts/patco_discover_fetch.py --state-dir out/v5/discovery/live_replay/cache \
      --offline-page patco/live/schedules.asp.html --fetched-at 2026-12-26T18:19:41-05:00 --cache-only \
      --out out/v5/discovery/live_replay/replay_result_run1.json
  ```
- **What it did:** 0 requests. It published 2026-12-25, 12-26 and 12-27 as `pdf`. 12-24 is older than yesterday, so it was not published.
- **Determinism:** a second run from an empty state gave identical output, apart from the state-dir path inside `local_path`.

The entry for 2026-12-25, from `out/v5/discovery/handoff_example_2026-12-25.json`:

```json
{
 "alert_only_reasons": [],
 "date_notes": [],
 "date_status": "agreed",
 "files": [
  {
   "advisory": [],
   "alert_only_reason": null,
   "bytes": 372334,
   "change": "new",
   "date": {
    "action": "publish",
    "basis": ["pdf_title", "link_text", "filename"],
    "decided": true,
    "dissent": [],
    "found": {
     "filename": {"date": "2026-12-25", "text": "2026-12-25_ChristmasDay.pdf", "unresolved": false,
                  "weekday_mismatch": false, "weekday_stated": null, "year": "explicit"},
     "link_text": {"date": "2026-12-25", "text": "Friday, December 25, 2026", "unresolved": false,
                   "weekday_mismatch": false, "weekday_stated": "friday", "year": "explicit"},
     "pdf_title": {"date": "2026-12-25", "text": "FRIDAY, 12/25", "unresolved": false,
                   "weekday_mismatch": false, "weekday_stated": "friday", "year": "inferred"}
    },
    "notes": [],
    "notify": false,
    "page_text_source": "link_text",
    "policy": "alert_link_date",
    "ref_date": "2026-12-26",
    "rule": "patco-dates-1",
    "service_date": "2026-12-25",
    "sources": {"filename": "2026-12-25", "link_text": "2026-12-25", "pdf_title": "2026-12-25"},
    "status": "agreed",
    "trip_updates_allowed": true
   },
   "date_sources": {"filename": "2026-12-25", "link_text": "2026-12-25", "pdf_title": "2026-12-25"},
   "directions": ["eastbound", "westbound"],
   "final_url": "https://www.ridepatco.org/schedules/2026-12-25_ChristmasDay.pdf",
   "group_status": "single",
   "href": "https://www.ridepatco.org/schedules/2026-12-25_ChristmasDay.pdf",
   "http_status": 200,
   "kind": "pdf",
   "label": null,
   "link_text": "Friday, December 25, 2026",
   "local_path": "/private/tmp/claude-502/s/501699055294/scratchpad/out/v5/discovery/live_replay/cache/files/3c6f9509a949f7c37e7f6eb7d6f09d156c60968b07a353ca58bfc5843573fc77/body.bin",
   "meta_error": null,
   "mode": "pdf",
   "service_date": "2026-12-25",
   "sha256": "3c6f9509a949f7c37e7f6eb7d6f09d156c60968b07a353ca58bfc5843573fc77",
   "stale": false,
   "status": "ok",
   "status_group": "use",
   "title": "FRIDAY, 12/25",
   "trip_updates_allowed": true,
   "url": "https://www.ridepatco.org/schedules/2026-12-25_ChristmasDay.pdf"
  }
 ],
 "group": {
  "directions": {"https://www.ridepatco.org/schedules/2026-12-25_ChristmasDay.pdf": ["eastbound", "westbound"]},
  "duplicates": [],
  "revision_chosen": [],
  "revisions": [],
  "status": "single",
  "superseded": [],
  "unpublished": [],
  "urls": ["https://www.ridepatco.org/schedules/2026-12-25_ChristmasDay.pdf"]
 },
 "mode": "pdf",
 "service_date": "2026-12-25",
 "trip_updates_allowed": true
}
```

The same date, alert-only variant: `out/v5/discovery/handoff_example_meta_failed_2026-12-25.json`. It uses the same page and cache, with each PDF's metadata replaced by the extraction failure that live run 1 hit. It gives `mode: alert_only`, `alert_only_reasons: ["pdf_meta_failed"]` and `date_status: agreed` (link text and filename agree). It is a simulation on real inputs, not a separate live run.
