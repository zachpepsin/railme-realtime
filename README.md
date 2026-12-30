# railme-realtime

An hourly GitHub Actions job that turns PATCO's special-schedule PDFs into one GTFS-RT file for RailMe:

https://zachpepsin.com/railme-realtime/patco/realtime.pb

It replaces the PATCO special-schedule alerts that used to be written by hand in `feedData.json`.
No LLMs: the same inputs always give the same file, byte for byte.

## What the file holds

- **Alerts** for each special-schedule date up to 7 days ahead, for agency `PATCO`. Each one stops showing when
  the special part of its day ends.
  - When the date's train changes are in the file: "On December 26th, PATCO is operating on a special schedule."
  - When they couldn't be made (see below): "...on a special schedule that is not reflected in RailMe."
- **Trip updates** for yesterday's, today's and tomorrow's service dates (later dates get the alert only):
  - `DELETED` for each RailMe train that the special schedule removes (by RailMe `trip_id` and `start_date`).
  - `NEW` for each train that the special schedule adds, with every stop's scheduled times, its headsign
    (`trip_properties.trip_headsign`) and its wheelchair accessibility (`vehicle.wheelchair_accessible`, copied from
    RailMe's static trips when they all agree). Every stop is `NO_DATA`, since the PDF gives the schedule but no
    predictions. Their trip IDs look like `PATCO_SPECIAL_20261226_W_0745`.
- `header.feed_version` is the RailMe static folder the trip updates were made from, e.g. `patco_20251201_faresV2`.
  RailMe 4.1 ignores the trip updates (but still shows the alerts) when a different folder is installed.
- `header.timestamp` is the time of the last hourly run that published, whether or not the content changed (a
  heartbeat), so RailMe's "Last updated" shows when the job last checked. RailMe only reprocesses a feed when its
  timestamp goes up, so it must never go backwards; the workflow reads the live file before each run to make sure of
  that. A run that publishes nothing (exit 2) leaves the live file, and its timestamp, as they are.

What RailMe shows:
- **4.1 and later:** removed trains are hidden, added trains are shown with an "ADDED" label and open in trip
  details with their scheduled stop times, and the alerts are in the alerts dialog.
- **4.0.x:** only the alerts. It ignores the trip updates.

## How one hourly run works

All of this is `patco/patco_hourly.py`, which runs the other scripts in `patco/`:

1. **Find the PDFs** (`patco_discover.py`, `patco_discover_fetch.py`): read
   https://www.ridepatco.org/schedules/schedules.asp, find the special-schedule links, and download new or changed
   PDFs. PATCO sometimes changes a PDF without changing its URL, so files are tracked by their content.
2. **Work out the date** of each PDF from its title, link text and file name (`patco_dates.py`).
3. **Read the PDF** with three separate readers (`patco_pdf_parse_v3.py`, `v3_grid_layout.py`,
   `v3_grid_plumber.py`; one of them uses `pdftotext`). `patco_pdf_agree_v3.py` only accepts the reading when they
   agree on every cell.
4. **The owner rule** (`patco_special_diff.py`): for each highlighted block of trains, remove the RailMe trains
   that leave their first station between the non-highlighted trains just before and just after the block, then
   add the highlighted trains. The non-highlighted parts of the PDF are never followed. A fully highlighted PDF
   replaces the whole day. Details: `docs/POLICY_OWNER.md`.
5. **Build, combine and check** the file (`patco_build_feed.py`, `patco_combine_feeds.py`,
   `patco_validate_feed.py`).
6. **Publish** to GitHub Pages (every run that exits 0 or 3, because the timestamp moves each time).

When a PDF can't be read safely (the readers disagree, the date is unclear, the highlighted block's edges are
uncertain, and so on), that date gets the "not reflected in RailMe" alert only, and an issue opens.

Exit codes of `patco_hourly.py`:
- `0` published.
- `3` published, but some trip updates were held back because of an error. Those dates say "not reflected in
  RailMe".
- `2` nothing published: the live file stays exactly as it was (e.g. the schedules page couldn't be read).
- anything else: a crash. The run fails and GitHub e-mails you.

## When an issue opens

The workflow opens GitHub issues labelled `patco-rt`. There is one issue per problem: a later run updates it
instead of opening another, and closes it once the problem is gone. Each issue says what happened and what to do.

**To stop publishing a special** (for example PATCO cancelled it but still links the PDF somewhere on the page):
add the PDF's URL, as the issue prints it, to `patco/suppress_urls.json` and commit. For example:

```json
["https://www.ridepatco.org/schedules/TW_2026-12-27.pdf"]
```

The next hourly run drops it. Remove the entry once its date has passed. To suppress nothing, the file must hold
`[]` (a missing or broken file opens an issue, and the last good list keeps being used).

## Setup (once)

1. Push this repo to GitHub as a **public** repo named `railme-realtime`.
2. Settings → Pages → Build and deployment → Source: **GitHub Actions**. The account's custom domain
   (`zachpepsin.com`) makes the site `https://zachpepsin.com/railme-realtime/`.
3. Check that https://zachpepsin.com/railme/privacypolicy.html still loads before and right after the first deploy.
4. Let the tests workflow pass (it runs on every push).
5. Run "PATCO special schedules (GTFS-RT)" once by hand and check the feed URL (see "Running it by hand" below).
6. Let it run as a trial for about a week. Then, in one commit to the RailMe data repo, add the URL to the PATCO
   entry's `realtimeFeeds` in `prod/feedData.json` and remove the hand-written PATCO special-schedule alerts.

When the PATCO static schedule changes (a new `prodCsvFolder` in `feedData.json`), nothing needs to change here:
each run reads the folder that `feedData.json` names.

## Running it by hand

To run the job now instead of waiting for the next hourly run (e.g. right after pushing a fix):

- On GitHub: Actions → "PATCO special schedules (GTFS-RT)" → Run workflow → Run workflow (branch `main`).
- Or with the GitHub CLI:

```bash
gh workflow run patco-rt.yml -R zachpepsin/railme-realtime
```

Then follow it. Wait a few seconds first: a new run takes a moment to show up in the list.

```bash
id=$(gh run list -R zachpepsin/railme-realtime --workflow patco-rt.yml -L 1 --json databaseId -q '.[0].databaseId')
gh run watch "$id" -R zachpepsin/railme-realtime --exit-status
```

A green run doesn't always mean something was published:

- The **deploy** job must have run. It is skipped when the run published nothing (exit code 2, e.g. the schedules
  page couldn't be read).
- The run summary says what happened (exit code, what was found on the page, what was published):

```bash
gh run download "$id" -R zachpepsin/railme-realtime -n patco-rt-notifications -D "/tmp/patco-run-$id" && cat "/tmp/patco-run-$id/run_summary.md"
```

- To check the live file (the `?x=` part skips a cached copy; a new deploy can take up to about 10 minutes to show):

```bash
curl -sS -o /tmp/rt.pb -w '%{http_code} %{size_download}\n' "https://zachpepsin.com/railme-realtime/patco/realtime.pb?x=$(date +%s)"
```

Don't use "Re-run jobs" on an old run; start a new run instead. A re-run uses that run's commit, not your latest
push, and "Re-run failed jobs" would deploy that run's older file, while the feed's timestamp must never go backwards.

## Keeping the hourly job running

GitHub turns off scheduled workflows in a public repo after 60 days with no activity in the repo, and this job
never commits. GitHub e-mails you before it happens; turn it back on from the Actions tab. (A small monthly job that
calls GitHub's "enable workflow" API is a common way to avoid this without commits, but GitHub doesn't document
that it resets the 60 days.)

## Running it on your computer

```bash
python3 -m venv .venv
.venv/bin/pip install -r patco/requirements.txt
.venv/bin/python -I tests/run_all.py
```

`pdftotext` must be installed too (`brew install poppler`, or `poppler-utils` on Linux). `run_all.py` takes about
2 minutes and prints one line per suite; `python -I tests/test_<name>.py` runs one suite.
`tests/fixtures/README.md` lists every fixture and where it came from. The top of `patco/patco_hourly.py` lists every
option, including `--offline`, which runs from a saved page and saved PDFs with no network.

## Layout

- `patco/`: the scripts, `requirements.txt` (exact versions) and `suppress_urls.json`.
- `tests/`: tests and their fixtures (saved pages, PDFs, and a copy of the RailMe static folder).
- `docs/`: notes written while building this. They name the scripts' old folder (`scripts/`), now `patco/`.
  - `POLICY_OWNER.md`: the owner rule in full detail.
  - `DISCOVERY.md`: what discovery hands to the builder, and the date rule.
  - `APP_CHANGE.md`: what RailMe 4.1 does with the file, and the go-live order.
  - `action_versions.txt`: the GitHub Actions versions the workflow pins.
- `.github/workflows/patco-rt.yml`: the hourly job. `.github/workflows/tests.yml`: the tests.

Every downloaded page and PDF is treated as data: never run, and PDFs are only opened in a separate process with
limits on time and size.
