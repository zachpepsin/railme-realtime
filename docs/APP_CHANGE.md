# RailMe 4.1: handle the PATCO special-schedule feed

Line numbers are from RailMeApp branch `feature/4.1.0` at commit 049a692 (read with `git show HEAD:<file>`, nothing
in the app repo was changed). The feed is one file, https://zachpepsin.com/railme-realtime/patco/realtime.pb (repo
name to be confirmed). It holds alerts and trip updates (FULL_DATASET) and is listed under the existing feedData key
`realtimeFeeds` (out/v5/feeds/proposed_feedData_patco.json), like the SEPTA and NJT feeds. No new key and no change
to `FeedData` or to how the app finds its realtime URLs.

Because the key is the one 4.0.x already reads, 4.0.x riders get the feed too (see "4.0.x" below): they see its
alerts, and they ignore its removed and added trains.

## What 4.1 must ship

The PATCO feed describes a special schedule as `DELETED` RailMe trips plus `NEW` trips (start_date = the service
date, except a train printed before 1:00 on the Sunday the clocks go back: GTFS times can't be negative, so it is on
Saturday's service day, after 24:00). The alert of such a date says only "On December 26th, PATCO is operating on a special schedule." (dates
without trip updates add "that is not reflected in RailMe"). The alerts make no claim about what RailMe shows, so
they are true on 4.0.x and when 4.1 skips the trip updates (owner decision 2026-12-27). Today both cases are TODOs in
`ScheduleViewModel.kt`:

- `DELETED`, lines 865-871: `// TODO Remove DELETED trips from the schedule list`. Without it, the trains the special
  schedule removes stay in the list, labeled CANCELED in red (ScheduleFormatter.kt:196-206 treats CANCELED and
  DELETED alike, with `// TODO Suppress DELETED trips from the schedule list entirely instead of labeling them`).
- `ADDED`/`NEW`, lines 835-844: `// TODO Add support for ADDED/NEW trains (requires checking schedule items for trips
  that are not in the static GTFS)`. Without it, the special trains never appear.

4.1 reads `realtimeFeeds` from its first release. Without both of these it would show the trains the special schedule
removes, labelled CANCELED, and miss the added ones. So DELETED-hiding and NEW-injection (with their
stop_time_updates, which carry the times) must be in 4.1 when it ships, not added later. Trip detail already treats DELETED as
"should not normally be reachable" (TripDetailViewModel.kt:686-688).

### Every PATCO reprocess must start from the static schedule (v5r2, review finding F1)

The PATCO feed takes trip updates away again: when PATCO withdraws or revises a special schedule, when a date falls
back to alert only, when the RailMe folder changes, and when a date's trip updates expire. On `feature/4.1.0` the
schedule screen does not undo what an earlier message did. `processRealtimeFeeds` starts from the items already on
screen and resets only `isAlert` (ScheduleViewModel.kt:636-638,
`currentState.scheduleItems.map { it.copy(isAlert = false) }`). `status` and `delay` are written only for trips that
are in the new message (lines 882-885). So a train marked DELETED by one message stays DELETED (shown as red CANCELED
today, hidden once DELETED-hiding is in) after a message that no longer mentions it, until the screen is rebuilt from
scratch. A freshly opened screen shows it as normal. The review's emulation counted 33 to 44 trains wrongly shown as
CANCELED on an open screen (adv5/r2_feed app_sticky_sim1.txt and app_sticky_sim2.txt).

So, as part of the DELETED/NEW work, 4.1 must, on every PATCO reprocess:

- rebuild the schedule items for the displayed date from the static list (or from a saved copy of the items as they
  were before any realtime was applied), which clears `status`, `delay`, DELETED-hiding and every injected NEW
  trip;
- then apply the current message only.

Trip detail already does this for stop status: it resets every stop to `NoInformation` before applying a message
(TripDetailViewModel.kt:573-579). Its trip-level state needs the same treatment once NEW trips can be opened.

Test before release: open the PATCO schedule for a date, publish a feed with trip updates for that date, then publish
one without them. The open screen must then match a freshly opened one: no train CANCELED or hidden, no NEW train
left. (v5r4 fix1, adv5 r5 I6: a single hourly run whose page says "None at this time." no longer does this. Since
v5r4 a special that disappears from the page is still published on that first run and only withdrawn on the second
run in a row that does not list it, so the feed without its trip updates comes one hour later. For this test,
either let two hourly runs see the page without the special, or put the special's PDF URL in the owner's suppress
file, patco/suppress_urls.json, which removes it on the next run.)

The schedule screen only reprocesses a feed when `header.timestamp > lastProcessed` (ScheduleViewModel.kt:594-596;
TripDetailViewModel.kt:532-534). patco_combine_feeds.py raises the timestamp strictly on every hourly run that
publishes (a heartbeat: max(run time, previous + 1)), whether or not the content changed, so the app reprocesses the
PATCO feed about once an hour even when nothing changed. That is harmless as long as every reprocess starts from the
static schedule (above). (v5r1: the timestamp never moves backwards, and the workflow does not deploy when it cannot
read the live file.)

### Apply PATCO trip updates only for the static folder they were built against (v5r1, review finding R1-F2)

RailMe's PATCO trip_ids are not stable across static releases. Between the folders `patco_20250901` and
`patco_20251201` all 552 trip_ids are reused for different trips (checked in
out/v5/repair_r1/repro/feed_before/trip_id_reuse.txt). A trip update built against one folder and read by an app that still has the other folder loaded
would delete and move the wrong trains. The feed carries the folder it was built against in `header.feed_version`
(it equals feedData `prodCsvFolder`; patco_hourly.py now refuses to publish trip updates when it does not). So, as
part of the DELETED/NEW work above, 4.1 must:

- apply a PATCO `trip_update` only when `feedMessage.header.feedVersion` equals the PATCO folder the app has loaded
  (the `prodCsvFolder` it downloaded and opened), and otherwise skip every trip update in that message;
- in that mismatch case still show the message's alerts as they are. Their text makes no claim about what RailMe
  shows, so it stays true; no special handling is needed.

This check costs one string compare per message. Without it, the hours between a static GTFS update in feedData and
the app downloading it are a window where trip updates point at the wrong trains.

### "Last updated" in trip detail (v5r1, review finding R1-F7)

Trip detail shows "Last updated" from the newest `header.timestamp` of all feeds it read
(TripDetailViewModel.kt:591-592 and :848, TripDetailScreen.kt:551-558). The PATCO feed's `header.timestamp` is the
time of the last hourly run that published (a heartbeat), so for a PATCO trip it shows when the job last checked:
normally under about an hour ago (plus Pages caching). When runs stop publishing (exit 2, or the live file could
not be read), the live file and its timestamp stay as they were, so the time grows old, which is accurate. No app
change is needed for this.

### Show feedData alerts before (and without) a successful fetch (v5r3, review finding R3-F1)

In 4.1 the feedData alerts reach the screen only in the branch where there is no realtime URL
(ScheduleViewModel.kt:528-533), or through `processRealtimeFeeds` (:652-653, then `alerts = alertArrayList` at :980).
`processRealtimeFeeds` runs only for a feed that was fetched and parsed and has a timestamp above 0 (:589-596), and
`getRealtimeFeed` returns null on any exception (:611-619). Once `realtimeFeeds` lists the PATCO URL, PATCO's
hand-written feedData alerts (the open-ended "Possible Special Schedule", service notices) would therefore disappear
whenever realtime.pb cannot be fetched or parsed: a 404 before the first deploy, a Pages or DNS outage, a captive
portal. 4.0.x has the same gap and cannot be fixed without a release (see "4.0.x" below). Fix: right after `feedDataAlerts = getFeedDataAlerts(feedData)` (:518), before polling
starts, call `updateSuccessState { it.copy(alerts = feedDataAlerts) }`, so the feedData alerts show until the first
successful fetch replaces the list. (Static trace of 049a692; not run on a device.)

### Go-live order (owner's plan, 2026-12-27)

1. Ship 4.1.0 with the changes above while feedData does NOT list the PATCO feed yet. With `realtimeFeeds` empty
   for PATCO, 4.1 shows the feedData alerts and does not poll (ScheduleViewModel.kt:521-536,
   TripDetailViewModel.kt:460), so the hand-written alerts keep working on every version.
2. During the same time, deploy realtime.pb at its URL from its own repo and let it run hourly. No app reads it
   yet, so this is a free trial run: compare what it publishes with the alerts you write by hand, and test a local
   4.1 build against it (for example a debug build pointed at a test copy of feedData that lists the URL; do not
   commit that change).
3. After about a week (check the share of 4.1 in Play Console's installs by app version; feedData's
   `minAppVersionCode` is not read by any current version, so it can't prompt anyone), add the URL to `realtimeFeeds`
   in the PATCO entry and, in the same commit, remove the hand-written PATCO "Special Schedule" alerts (next
   section).

After step 3, riders still on 4.0.x see the feed's alerts with regular train times (see "4.0.x"), and 3.x riders
see no PATCO special alerts at all (3.x reads only `rtServiceAlerts`/`rtTripUpdates`, which stay empty).

## Hand-written PATCO alerts must stop when the feed goes live

The app appends both lists. The schedule list starts from the feedData alerts (`ArrayList(feedDataAlerts)`,
ScheduleViewModel.kt:652-653), and every matching feed alert is added to it (`alertArrayList.add(alert)`, :937). A
special schedule still written by hand in `feeds[patco].alerts` would be shown twice in 4.1: once as the hand-written
"not reflected in RailMe" text, and once as the feed's alert. So on the day the feedData entry goes live, stop adding "Special Schedule" entries for PATCO to
feedData.json (4.0.x appends both lists the same way). The generic "Possible Special Schedule" entry (startDateTime 2026-12-28T04:00, no
end) would also show next to the automated alerts, in 4.0.x and 4.1 alike. Removing it is the owner's call.

## 4.0.x

4.0.1 reads `realtimeFeeds`, so it fetches this feed every 15 seconds like 4.1 (checked on tag v4.0.1,
ScheduleViewModel.kt:510-545):
- **Alerts:** shown, matched by active period and informed entity exactly as in 4.1. With the hand-written alerts
  stopped, this is how 4.0.x riders learn about PATCO specials.
- **Trip updates:** 4.0.1 ships gtfs-realtime-bindings 0.0.8, which has no DELETED or NEW. Those values read as
  SCHEDULED. A DELETED trip has no stop_time_updates, so the trip shows as normal. A NEW trip's trip_id is not in
  the static data, so it is ignored. No crash. 4.0.x therefore shows the regular train times on a special day. That
  is why the alerts make no claim about what RailMe shows (owner decision 2026-12-27: the alert of a date with trip
  updates ends "...PATCO is operating on a special schedule.").
- **Feed unreachable:** like 4.1, 4.0.1 shows feedData alerts only after a realtime fetch succeeds
  (ScheduleViewModel.kt:516-523), so if the host is down, 4.0.x PATCO riders see no alerts at all. That cannot be
  fixed without a 4.0.x release; the 4.1 fix is in "Show feedData alerts before (and without) a successful fetch".

The legacy keys `rtServiceAlerts` and `rtTripUpdates` stay `""`.
