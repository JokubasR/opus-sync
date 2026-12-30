# How Opus sync works

## What the station tells us

An **airplay** is one artist, title and broadcast time reported by LRT. A **song key** is the lowercase artist and title pair used by the original SQLite cache. A **recording** is a Spotify track URI. Two credits can refer to the same recording. An **entry** is an occurrence at a position in a playlist. Deleting the wrong occurrence matters when the same URI appears twice.

The **window** covers up to 72 elapsed hours of LRT history. The station can return less history. A **snapshot** pairs the Spotify revision with the entry positions, dates and URIs read for that revision. A **plan** lists the additions and specific occurrences to remove from that snapshot. A **verified** playlist has either the expected revision on a run without changes, or a stable new read revision with the exact planned track order and retained entry positions and dates after edits.

## Architecture

```text
opus_sync.py
  ├─ read configuration, acquire the store lock, obtain credentials
  ├─ feed.fetch_opus → feed.window
  ├─ sync.run
  │    ├─ catalog.resolve → overrides → cache → matching.queries + choose
  │    ├─ playlist.read_snapshot → playlist.plan for each target
  │    ├─ check both plans → preview ends here
  │    └─ playlist.apply_plan → verify → checkpoint
  └─ summarize → JSON or portable HTML

spotify.Gateway   counts requests, enforces preview mode and handles retries
store.Store       owns SQLite and checkpoints across scheduler invocations
demo.DemoSpotify  implements the same calls with an in-memory catalog
```

The previous script mixed feed parsing, a live network client, SQLite access, search and playlist edits. It kept the earliest repeat, could take the first search result without confirming the artist and read all pages on every run. A single LRT timeout could end a whole scheduled run. Separating the decisions from I/O makes it possible to test a real run without a Spotify account.

Python 3.13 fits the existing DietPi Docker job, Spotipy login flow and SQLite volume. The measured improvement came from skipping repeated network requests. A language change would still require the same API exchanges. The runtime has no web service, background worker, separate database or front-end build step.

## Safety and recovery

| Condition | Behavior | Operator action |
| --- | --- | --- |
| Empty feed, newest valid play older than 6 hours, under 24 hours of coverage or fewer than half the rows usable | Stop before any Spotify catalog lookup. | Inspect station availability and timestamps. |
| No matches or fewer than half the unique songs matched | Stop before playlist changes. | Check the source credits, account and search results. |
| At least 10 proposed deletions and over half of either playlist | Block both plans. | Inspect a dry run. Use the override only for a deliberate large cleanup. |
| Spotify returns 429 | Persist a retry deadline, falling back to 60 seconds plus a one second margin. | Let the timer try after that deadline. |
| Connection failure, timeout or transient server error | Retry a read at most twice, with 1 and 2 second delays. | Check the history if the next timer also fails. |
| Revision changes during initial pagination | Throw away the mixed pages and read once more from the start. | If the second read fails, wait for edits to settle. |
| After a write, Spotify still shows the old revision, changing pages or a different sequence | Back off between verification reads for up to 105 seconds of waiting per batch. Only fetch pages once the revision advances. Never repeat the write. | If still inconsistent, inspect the playlist before another run. |
| Ambiguous append | Save intent before sending the batch. Force a fresh item read on the next run. Block if a changed revision still hides a requested addition. | Review the URI in Spotify. Resolve availability or suppress a bad match through an override. |
| Failure during writes | End the run. Checkpoint each verified playlist. | Inspect the playlist and the verified list in history. The next run computes the remaining work. |

Writes are grouped into batches of at most 100. The job checks the revision before each batch and reads all pages after every write. Spotify's write receipt and subsequent read revision can differ. The read revision must advance and stay stable across pagination, the full URI sequence must match, and retained entries must have their expected positions and dates. Only then can that observed revision be used for the next edit. It deletes high positions first, passes the snapshot ID and reads the final result back. A database lock prevents two instances using the same volume from planning concurrently.

There is no transaction spanning Spotify playlists. An external edit can land between a revision check and an append. A verification failure can therefore leave a partial update. The job never automatically resends a failed mutation within the same run. Unrecognized page layouts fail closed. An unavailable item with no URI cannot be identified until Spotify exposes it.

The four existing lookup tables remain in place. Additive tables hold snapshots, the last 100 summaries, request cooldowns and outstanding appends. The sync also stores daily search failure reasons and one unmatched song list, committed with the latest successful live summary. The dashboard checks the run ID and count before displaying that list. Existing positive matches are trusted, including any old mistakes. The report distinguishes cache hits, manual decisions, search ranks, rejected candidates and missing results. Its elapsed time measures sync processing, excluding the initial LRT fetch, login and report rendering.

## What to build next

1. **Measure review quality.** The optional [review worker](dashboard/review/README.md) now checks station history, Spotify and optional OpenAI suggestions after a successful sync. Approved suggestions live in a separate SQLite database and enter the next sync as overrides. Group recurring unverified credits by frequency. Use a labeled sample to check false matches and missed matches before loosening any rule.
2. **Detect a silent outage.** An independent check should alert after two missed successful apply runs and clear on recovery. Track the date of the last successful browser authorization separately from routine access token refreshes. Use it for advance renewal warnings. Keep alerts free of song lists, credentials and callback URLs.
3. **Keep a broadcast archive.** Save timestamped plays before grouping them into songs, deduplicating overlapping feeds by station, timestamp and song key. Track coverage gaps. This enables “what played last night?”, weekly discoveries and monthly rotation charts. The rolling playlist and current run summaries alone cannot answer those questions.
4. **Improve DnB selection.** Artist tags can include UK garage and jungle while missing a remix by another producer. Add per-recording include and exclude decisions, then compare a sample with listener judgments. Preview a new rule set before applying it to the public list.
