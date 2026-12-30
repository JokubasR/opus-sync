# Opus LAN dashboard

Open `http://<DietPi IPv4>:8787/` from the same LAN. Select **Run history** to inspect saved syncs, filter failures or see previews. Expand any run for its planned and verified changes. Hover over the chart or focus it and use the arrow keys to inspect a point.

## Unmatched songs

Select **Unmatched** or click the unmatched count in **Latest run**. Search by artist or title and filter by reason. The list shows each station credit once, with its most recent airplay in Vilnius time. The Spotify link opens a search for that artist and title in a new tab.

With the optional [review queue](review/README.md), **To review** compares LRT credits with Spotify recordings. Review decisions require a separate HTTPS page and a private reviewer token. The original HTTP dashboard remains read-only.

| Reason | Meaning |
| --- | --- |
| Unverified results | Spotify returned candidates but none passed the recording checks. |
| No results | The searches returned no candidates. |
| Cached miss | A previous search failed and the original reason is unavailable. The next daily search will record the reason. |
| Skipped by rule | A manual override explicitly excludes this credit. These songs have their own count. |

Only the latest successful live sync publishes song details. A preview, failed run or blocked run leaves the previous list in place. The dashboard needs an updated sync image and one successful scheduled run to populate this view. Older summaries contain only counts. The match rate includes all unique songs in its denominator, including skipped credits.

## What the status means

- **In sync** means the latest live job succeeded, its timer is active, the schedule is known and there are no outstanding appends or Spotify pauses. A successful dry run cannot hide a failed live job.
- **Syncing** means the systemd job is running. Spotify can take several minutes to reflect a sequence of edits. The dashboard reads saved summaries and the last known playlist counts during this time.
- **Sync issue** identifies failed or blocked jobs and a stopped timer. Expand the affected row to see a sanitized explanation. A failed job may have made partial changes. A dash in a changes column means they were not verified.
- **Check sync** flags missing scheduler information, a sync more than 45 minutes old, a pending addition or a Spotify rate limit.
- **Offline** means the browser could not refresh. A previously loaded snapshot stays on screen with its timestamp until the connection returns.

The graph and live totals exclude previews. Match rate is the share of unique artist/title pairs with a Spotify match. Different pairs can resolve to the same recording. Processing time includes Spotify requests and verification waits, and excludes initial sign-in and the LRT download. History covers the latest 100 saved runs, including previews.

## Install on DietPi

The host needs Docker, systemd with JSON timer output, jq, and the existing `opus-spotify-sync.timer`, `opus-spotify-sync.service` and `opus_cache` volume. The dashboard uses the existing `python:3.13-slim` Docker image. There are no Python package dependencies. Run these commands from a checkout on the host. Choose the address and prefix assigned to the host LAN interface, and a free port.

```sh
sudo install -d -m 755 /opt/opus-dashboard/opus /opt/opus-dashboard/dashboard/web
sudo install -m 644 opus/__init__.py opus/dashboard_*.py opus/reviews.py /opt/opus-dashboard/opus/
sudo install -m 644 dashboard/web/* /opt/opus-dashboard/dashboard/web/
sudo install -m 755 dashboard/collect-schedule /opt/opus-dashboard/dashboard/
sudo install -m 644 dashboard/systemd/* /etc/systemd/system/
printf 'OPUS_LISTEN=192.168.1.235/24\nOPUS_PORT=8787\n' | sudo tee /etc/default/opus-dashboard
sudo systemctl daemon-reload
sudo systemctl enable --now opus-dashboard-schedule.timer opus-dashboard.service
```

For an update, copy the changed files again, run `sudo systemctl daemon-reload` and restart the dashboard with `sudo systemctl restart opus-dashboard.service`. Web assets load at startup. Keep the LAN address stable with a DHCP reservation or update `/etc/default/opus-dashboard` if it changes.

## Access and maintenance

This is an unauthenticated, read-only HTTP page for a trusted private network. Devices on the configured subnet can see run statistics, the station artist, title, airplay time and reason for each unmatched or skipped credit, plus suggested recordings and review decisions when enabled. Use the numeric IP and port directly. Keep both ports off internet-facing proxies and router forwarding rules.

The HTTP process runs as an unprivileged user in a read-only container. It accepts only the configured IP as the Host header and checks the direct peer against the configured network. It serves three web assets and `/status.json`. The database is mounted read-only and the token file is masked. The container has no application configuration, Docker socket or systemd access. Only the small host-side timer collector reads systemd. It publishes the two unit states and next timer deadline to a temporary file in `/run` and replaces the previous snapshot atomically.

The scheduler refreshes every 30 seconds. The browser polls every 30 seconds while visible. A snapshot older than 100 seconds is treated as unavailable. Browsing the dashboard causes no calls to Spotify or LRT.

```sh
sudo systemctl status opus-dashboard.service
sudo systemctl list-timers opus-dashboard-schedule.timer opus-spotify-sync.timer
sudo journalctl -u opus-dashboard.service -u opus-dashboard-schedule.service -n 25
sudo cat /run/opus-dashboard/schedule.json
```

To stop the dashboard independently of playlist synchronization, run `sudo systemctl disable --now opus-dashboard.service opus-dashboard-schedule.timer`.
