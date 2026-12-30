# LRT Opus → Spotify

This one-shot job turns recent [LRT Opus airplay](https://www.lrt.lt/api/json/rds?station=opus) into a public Spotify playlist. An optional second playlist keeps up to 100 drum and bass selections. The job works with broadcast metadata and Spotify track IDs. It never downloads audio.

The optional [LAN dashboard](dashboard/README.md) shows sync health, the next scheduled run, verified playlist counts, unmatched songs and a history of recent changes. It runs separately from the sync and needs no Spotify credentials.

The optional [review queue](dashboard/review/README.md) checks local spelling variants and can ask OpenAI to suggest corrections to LRT credits. Every suggestion needs a verified Spotify candidate and a human decision before the sync uses it. No API key is required for local suggestions.

## Try it offline

Build the image and run a complete example without credentials. Open `reports/demo.html` to follow the same five fictional songs through three runs.

```sh
docker build -t opus-sync:local .
mkdir -p reports
docker run --rm --network none -v "$PWD/reports:/reports" opus-sync:local --demo --report /reports/demo.html
```

| Stage | What to look for |
| --- | --- |
| Preview | Four of five songs match. The correct artist for “Glass Viaduct” appears second. |
| Apply | The simulator adds three and removes one on the main playlist. Two DnB additions replace two older songs. The job reads both playlists back and checks the result. |
| Repeat | Both revisions are unchanged. Two simulated reads, no searches and no writes. |

The demo uses a temporary SQLite database, an in-memory Spotify client and the production sync logic. Its counts are deterministic. The report is a self-contained HTML file with filters and search.

## Set up the live job

1. Configure a Spotify application with the redirect URI `http://127.0.0.1:8888/callback`. Use dedicated public playlists owned by the account that will sign in. The cleanup rules also apply to manually added songs.
2. Copy `.env.example` to `.env` and run `chmod 600 .env`. Fill in `SPOTIPY_CLIENT_ID`, `SPOTIPY_CLIENT_SECRET` and `PLAYLIST_ID`. Use bare IDs. Leave `PLAYLIST_DNB_ID` empty to disable all genre lookups. `SENTRY_DSN` is optional.
3. Keep the token and SQLite database in the same persistent volume across builds. Reuse an existing `opus_cache` volume if available.

```sh
docker volume create opus_cache
```

### Authorize on DietPi

Build the image on the Docker host. From the computer with your browser, substitute the DietPi address for `HOST`. The command below assumes the local image tag above and the existing DietPi configuration path.

```sh
ssh -t -L 127.0.0.1:8888:127.0.0.1:8888 dietpi@HOST \
  'sudo docker run --rm --network host --env-file /opt/opus-sync/.env -v opus_cache:/data opus-sync:local authorize'
```

Open [the sign-in page](http://127.0.0.1:8888/start) on the browser computer within 15 minutes. Approve public playlist editing. The helper exits after saving `/data/.token-cache`. Keep the callback URL and cache private. An existing valid login works across upgrades.

Short-lived access tokens refresh automatically. Repeat the browser step before [refresh token expiry](https://developer.spotify.com/personal/documentation/web-api/concepts/refresh-tokens) or after `invalid_grant`. The job never asks for input. A legacy `SPOTIPY_REFRESH_TOKEN` is only used to bootstrap an empty cache. Remove it after successful authorization.

### Preview, apply and inspect

Run these commands from the directory containing `.env` on the Docker host. The preview updates local credentials, lookups, snapshots and history. It sends no playlist edits.

```sh
mkdir -p reports
docker run --rm --env-file .env -v opus_cache:/data -v "$PWD/reports:/reports" \
  opus-sync:local --dry-run --report /reports/preview.html
```

Inspect the **Additions** and **Removals** filters before enabling writes. The default command applies a freshly computed plan. It never replays the HTML preview.

```sh
docker run --rm --env-file .env -v opus_cache:/data opus-sync:local
docker run --rm --network none -v opus_cache:/data:ro opus-sync:local --history
```

| Option | Effect |
| --- | --- |
| `--dry-run` | Read LRT and Spotify, plan both playlists and update local state. |
| `--retry-misses` | Search again for today's misses. Use sparingly with `--dry-run` because each song can cost three searches. |
| `--report FILE.html` | Write a standalone report. Use a writable directory. Existing files at that path are replaced. |
| `--json` | Print an array with per-song decisions, Spotify calls, timings and planned changes. History contains summaries only. |
| `--history` | Read the ten newest summaries from the last 100 saved runs. No network or OAuth required. |
| `--allow-large-removal` | Override only the volume guard after reviewing a preview. All other checks still run. |

Exit status **0** means success, **1** means an operational failure and **2** means a blocked run or invalid CLI arguments. When a write fails, check `--history --json` for the list of verified playlists. An interrupted run can have applied part of the plan.

## How it chooses tracks

- Look back up to 72 elapsed hours from now. Interpret unzoned times in Vilnius and retain the latest valid play for each artist and title. LRT can supply a shorter window.
- Apply manual corrections first, then reuse known matches. For new songs, inspect up to five candidates per query and require both artist and title evidence. Keep version names such as remixes. Misses normally wait until the next Vilnius date.
- **Main** appends missing tracks in airplay order. A dated entry can expire once it has spent over 72 hours on Spotify and no longer appears in the current matches. A recent repeat protects an older entry. Existing songs stay in place.
- **DnB** prioritizes the latest qualifying airplays and fills spare slots with recent existing entries. Eligibility uses artist tags for drum and bass, DnB, jungle and UK garage. It is an approximation. When there are no qualifying songs the job leaves that playlist alone.
- Counts cover visible Spotify tracks. Episodes, local files and missing items stay untouched. Undated and restricted tracks are protected from cleanup, which can keep the total above 100.

### Correct a match

Use **Unmatched → To review** in the HTTPS dashboard to approve a suggestion, or create `overrides.json` in the cache directory. File overrides take precedence over dashboard decisions. Use a song's exact `key` from the JSON report and the correct track URI, or `null` to suppress it. Here is a fictional example.

```json
{
  "signal finch - glass viaduct": "spotify:track:Opus000000000000000004",
  "polar loom - no catalogue entry": null
}
```

With a named Docker volume, mount your file using `-v "$PWD/overrides.json:/data/overrides.json:ro"` in both preview and scheduled commands. A correction shadows cached results. Removing it restores the prior lookup. A suppressed track already in Spotify follows the usual cleanup rules.

## Operations

The job rejects stale, truncated or poorly matched inputs. It also blocks a plan that would remove at least ten tracks and more than half of either playlist. Review the reason in the output and consult [the design and recovery notes](CONTEXT.md).

The default cache directory is `/data`. `CACHE_DIR` relocates the token, corrections and default database. `CACHE_DB` overrides just the database path. `CLEAR_DNB_CACHE=1` clears per-track flags, retaining cached artist genres. Use it for one run only.

Existing DietPi installations can be inspected with these read-only commands.

```sh
sudo systemctl list-timers opus-spotify-sync.timer
sudo systemctl cat opus-spotify-sync.service
sudo journalctl -u opus-spotify-sync.service -n 25
```

Building `opus-sync:local` leaves the installed image and timer alone. When upgrading, keep the old image available and back up the volume between runs. Prevent overlapping jobs during the switch. Preview with the new image first, then change the image used by the service and verify the next run. Roll back by restoring the old image reference. Both versions use the original lookup tables.

## Development

Use Python 3.13 on Linux or macOS with a virtual environment, or run the isolated Docker tests. Neither approach needs credentials.

```sh
python3.13 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements-dev.txt
python -m pytest -q --cov=opus --cov=opus_sync --cov=authorize
ruff check .
ruff format --check .
mypy opus/ opus_sync.py authorize.py
python opus_sync.py --demo --report demo.html
```

```sh
docker build --target tests -t opus-sync:test .
docker run --rm --network none opus-sync:test
```

The runtime image excludes the test suite and development tools. See [CONTEXT.md](CONTEXT.md) for the architecture, failure cases and project ideas.
