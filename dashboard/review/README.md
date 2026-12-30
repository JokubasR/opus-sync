# Review suggested recordings

Open **Unmatched → To review** on your LAN. The existing HTTP page on port 8787 only displays suggestions. The HTTPS page on port 8788 also allows decisions. Verify the local certificate before entering the review token. Compare the station and Spotify credits side by side and open the Spotify link to check the recording, especially for remixes or live versions.

- **Approve** remembers this recording for that exact station credit. The next sync uses it if the song is still in the feed window. The usual playlist safety checks still apply.
- **Reject** dismisses the proposal and prevents repeat suggestions for this credit. Normal exact matching still runs.
- **Undo** cancels a decision for future runs. It cannot reverse a playlist edit that already happened. Pending suggestions only appear while their song remains unmatched. A local `overrides.json` entry takes precedence over any dashboard decision.

The token stays in page memory while unlocked. Lock after use. The page also locks automatically after 15 minutes without a decision. A stale page cannot overwrite a newer decision. Anyone on the configured subnet can read suggestions and decisions. Keep both ports private.

## Matching and limits

A separate systemd job runs after a successful sync. The job reads the latest unmatched LRT songs, skips intentionally ignored credits, checks previous station spellings, and searches Spotify for plausible corrections. It uses a read-only mount of the sync data and the current access token. If the token expires the next successful sync can refresh it. The review job has no code path for playlist edits.

If enabled, the OpenAI Responses API receives only original LRT artist and title strings and batch indices. Spotify results, track IDs, credentials and listener information stay out of the model input. The default model is `gpt-4.1-mini` with structured output and `store=false`. The [Spotify Developer Policy](https://developer.spotify.com/policy) restricts sending Spotify content to AI models. Every proposed spelling goes through local checks and a Spotify lookup. A single playable candidate matching the proposed credit and version is required. Multiple IDs, unsupported edits and unconfirmed guesses are held back.

By default the worker checks at most 20 songs per run and makes at most 80 Spotify searches. It respects Spotify pauses and caches failed local searches for seven days. It makes at most ten OpenAI requests per UTC day with at most ten songs per request. Empty answers and suggestions are cached for 30 days. Errors count toward the daily limit and trigger a one-hour backoff. Removing the key disables model requests. Neither API can approve a recording.

## Install on the existing DietPi host

First [install the current dashboard](../README.md) and build the updated sync image as `opus-spotify-sync:latest`. The example assumes the existing unit uses `/opt/opus-sync/.env`, the Docker volume `opus_cache` and that image tag. Compare `systemctl cat opus-spotify-sync.service` with [the drop-in](opus-spotify-sync.conf) and preserve any additional host flags. Run these setup commands from the project root between syncs.

```sh
sudo install -d -m 700 /etc/opus-sync
sudo install -d -m 750 -g 65534 /etc/opus-sync/admin
sudo install -d -m 770 -o 65534 -g 65534 /var/lib/opus-reviews
sudo touch /etc/opus-sync/openai.env
sudo chmod 600 /etc/opus-sync/openai.env
sudo docker run --rm --network none --user 65534:65534 \
  -v /var/lib/opus-reviews:/reviews --entrypoint python opus-spotify-sync:latest \
  -c 'from pathlib import Path; from opus.reviews import initialize; initialize(Path("/reviews/review.sqlite3"))'
sudo chown 65534:65534 /var/lib/opus-reviews/review.sqlite3
sudo chmod 660 /var/lib/opus-reviews/review.sqlite3
```

Generate the private reviewer token and a certificate for the exact LAN address. Keep the token and private key outside the web root and repository. For an existing installation, preserve these files. Renew the certificate before its expiry and verify the new fingerprint on each device.

```sh
sudo sh -ec '
  cd /etc/opus-sync/admin
  umask 077
  test -s token || openssl rand -hex 32 > token
  if ! test -s cert.pem && ! test -e key.pem; then
    openssl req -x509 -newkey rsa:3072 -sha256 -nodes -days 365 -keyout key.pem -out cert.pem \
      -subj "/CN=Opus LAN review" -addext "subjectAltName=IP:192.168.1.235" \
      -addext "basicConstraints=critical,CA:FALSE" -addext "extendedKeyUsage=serverAuth"
  fi
  chown root:65534 token cert.pem key.pem
  chmod 640 token cert.pem key.pem
  openssl x509 -in cert.pem -noout -fingerprint -sha256 -dates
'
sudo install -m 644 dashboard/review/*.service /etc/systemd/system/
sudo install -D -m 644 dashboard/review/opus-spotify-sync.conf /etc/systemd/system/opus-spotify-sync.service.d/review.conf
sudo systemctl daemon-reload
sudo systemctl enable --now opus-review-admin.service
sudo systemctl restart opus-dashboard.service
```

Set `OPENAI_API_KEY` in the private file with `sudo nano /etc/opus-sync/openai.env` to enable AI. Use one unquoted `NAME=value` per line. Leave it empty for local-only mode. Optional settings include `OPENAI_MODEL` and `REVIEW_LIMIT` (1–100). The worker reads these settings at each start. The dashboard has no access to this file. Retrieve the **reviewer token** from `/etc/opus-sync/admin/token` through a private SSH session. Never enter an API key in the dashboard.

Check the next successful sync and the worker with `sudo journalctl -u opus-review.service -n 15`. To run just the review worker while the Spotify access token is current, use `sudo systemctl start opus-review.service`. An inaccessible configured review database blocks the sync so existing approvals cannot silently disappear. Restore that database and its permissions before retrying. To revert the integration deliberately, disable the admin unit, move the review drop-in outside the unit directory and reload systemd. This stops applying saved decisions on future runs. Preserve the review database for recovery.
